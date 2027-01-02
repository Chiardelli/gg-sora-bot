"""Processa comandos, cliques em botões inline (`callback_query`) e conversa
contínua com memória com a Sora no Telegram.

Comandos disponíveis:
- /mood                  — abre seleção de humor com botões pra montar sua playlist
- /playlist [descrição]  — pede uma playlist sob medida de girl groups
- /coluna [tema]         — mini-coluna estilo @kpoppersensato sobre girl groups
- /curiosidade [grupo]   — curiosidade real sobre integrantes/bastidores de GGs
- /buzz (ou /trending)   — o que está em alta agora na bolha de girl groups
- /descobrir (/recommend)— sugere novos girl groups (title + b-side) pro seu gosto
- /edicao (ou /agora)    — recebe na hora a edição acumulada
- /fav Nome (/addgroup)  — acompanha um girl group de perto (YouTube + lançamentos)
- /unfav Nome            — remove dos favoritos
- /mute Nome (/block)    — silencia um grupo
- /unmute Nome / /muted  — gerencia silenciados
- /listgroups            — lista favoritos, silenciados e status do Radar
- /pausegroup / /resumegroup — pausa ou reativa um favorito
- /help                  — ajuda
- Conversa livre         — qualquer mensagem normal continua o papo com a Sora!
"""
from datetime import datetime, timedelta, timezone
import os
import re
import time

import yaml

from agent import run_sora_agent
from ai import (
    MOOD_LABELS,
    compose_daily_edition,
    generate_album_track_deep_dive,
    generate_gg_twitter_buzz,
    generate_group_discovery,
    generate_idol_curiosity,
    generate_kpop_column,
    generate_mood_playlist,
    generate_song_deep_dive,
    get_persona_source,
    is_enabled,
)
from comeback_calendar import format_calendar_view
from config import build_muted_set, is_group_muted, load_all_config, load_config, load_muted_groups, load_settings
from models import UpdateItem, normalize_group_name
from security import (
    get_http_session,
    safe_error_summary,
    sanitize_group_name,
)
from sources.itunes import find_album_artwork, find_artist_id
from sources.sns_selcas import fetch_fresh_selcas
from sources.youtube import find_channel_id
from sources.youtube_stages import fetch_recent_gg_stages
from state import (
    is_gist_sync_enabled,
    load_gist_text,
    load_state as load_full_state,
    save_gist_text,
)
from telegram_notify import (
    album_session_keyboard,
    answer_callback_query,
    build_message_batches,
    edition_action_keyboard,
    editorial_action_keyboard,
    esc,
    format_edition_fallback,
    mood_selector_keyboard,
    send_telegram_message,
    send_telegram_photo,
    shelf_keyboard,
)

MAX_QUESTION_LEN = 600
FREE_CHAT_MAX_CALLS = 12
FREE_CHAT_WINDOW_SECONDS = 300
MAX_CHAT_HISTORY = 8
MAX_TASTE_NOTES = 10
MAX_EDITORIAL_TOPICS = 16

TELEGRAM_API_BASE = "https://api.telegram.org"
GROUPS_BOT_PATH = "config/groups_bot.yaml"
CURATED_GROUPS_PATH = "config/groups.yaml"

ADD_GROUP_RE = re.compile(r"^/(?:fav|addgroup)(?:@\w+)?\s+(.+)$", re.IGNORECASE)
REMOVE_GROUP_RE = re.compile(r"^/(?:unfav|removegroup)(?:@\w+)?\s+(.+)$", re.IGNORECASE)
MUTE_GROUP_RE = re.compile(r"^/(?:mute|block|ignorar)(?:@\w+)?\s+(.+)$", re.IGNORECASE)
UNMUTE_GROUP_RE = re.compile(r"^/(?:unmute|desbloquear)(?:@\w+)?\s+(.+)$", re.IGNORECASE)
LIST_MUTED_RE = re.compile(r"^/muted(?:@\w+)?\s*$", re.IGNORECASE)
PAUSE_GROUP_RE = re.compile(r"^/pausegroup(?:@\w+)?\s+(.+)$", re.IGNORECASE)
RESUME_GROUP_RE = re.compile(r"^/resumegroup(?:@\w+)?\s+(.+)$", re.IGNORECASE)
LIST_GROUPS_RE = re.compile(r"^/(?:listgroups|grupos)(?:@\w+)?\s*$", re.IGNORECASE)
EDITION_NOW_RE = re.compile(r"^/(?:edicao|edição|agora)(?:@\w+)?\s*$", re.IGNORECASE)
MOOD_RE = re.compile(r"^/mood(?:@\w+)?(?:\s+(.+))?$", re.IGNORECASE)
PLAYLIST_RE = re.compile(r"^/playlist(?:@\w+)?(?:\s+(.+))?$", re.IGNORECASE)
ALBUM_RE = re.compile(r"^/album(?:@\w+)?(?:\s+(.+))?$", re.IGNORECASE)
SHELF_RE = re.compile(r"^/(?:estante|albuns|álbuns)(?:@\w+)?\s*$", re.IGNORECASE)
CALENDAR_RE = re.compile(r"^/(?:calendario|calendário|agenda|comebacks)(?:@\w+)?\s*$", re.IGNORECASE)
SELCAS_RE = re.compile(r"^/(?:selcas|fotos|bubble)(?:@\w+)?(?:\s+(.+))?$", re.IGNORECASE)
STAGES_RE = re.compile(r"^/(?:stages|performances|palcos)(?:@\w+)?(?:\s+(.+))?$", re.IGNORECASE)
TRACK_RE = re.compile(r"^/(?:faixa|musica|música|raiox)(?:@\w+)?\s+(.+)$", re.IGNORECASE)
COLUMN_RE = re.compile(r"^/(?:coluna|analise|análise)(?:@\w+)?(?:\s+(.+))?$", re.IGNORECASE)
CURIOSITY_RE = re.compile(r"^/(?:curiosidade|fato)(?:@\w+)?(?:\s+(.+))?$", re.IGNORECASE)
BUZZ_RE = re.compile(r"^/(?:buzz|trending|emalta)(?:@\w+)?\s*$", re.IGNORECASE)
DISCOVER_RE = re.compile(r"^/(?:descobrir|recommend)(?:@\w+)?\s*$", re.IGNORECASE)
ASK_RE = re.compile(r"^/ask(?:@\w+)?\s+(.+)$", re.IGNORECASE)
HELP_RE = re.compile(r"^/(?:help|start|commands|comandos|ajuda|menu)(?:@\w+)?\s*$", re.IGNORECASE)
STATUS_RE = re.compile(r"^/(?:status|saude|saúde|diagnostico|diagnóstico)(?:@\w+)?\s*$", re.IGNORECASE)
NEXT_TRACK_SHORTCUT_RE = re.compile(
    r"^(?:pr[oó]xima(?:\s+faixa|\s+m[uú]sica)?|next(?:\s+track)?|segue|continua)$",
    re.IGNORECASE,
)
NATURAL_ALBUM_RE = re.compile(
    r"(?:raio[\s-]?x\s+d[eo]\s+[áa]lbum|explorar\s+(?:o\s+)?[áa]lbum|faixa\s+a\s+faixa\s+d[eo]\s+[áa]lbum|dissecar\s+(?:o\s+)?[áa]lbum)\s+(.+)",
    re.IGNORECASE,
)
NATURAL_TRACK_RE = re.compile(
    r"(?:raio[\s-]?x\s+d[ae]\s+(?:m[uú]sica|faixa)|dissecar\s+a\s+(?:m[uú]sica|faixa))\s+(.+)",
    re.IGNORECASE,
)

HELP_TEXT = (
    "🌸 <b>Oi! Eu sou a Sora</b> — sua companheira de <b>girl groups e solistas femininas</b> no Telegram.\n\n"
    "Aqui é <b>zero boy groups e zero fofoca tosca coreana</b>:\n"
    "• 🎬 <b>Na hora:</b> MV oficial novo e álbum/single lançado\n"
    "• ☀️ <b>Almoço (12h):</b> giro enxuto + o que tá em alta na bolha GG\n"
    "• 🌙 <b>Noite (20h):</b> novidades + coluna estilo <i>@kpoppersensato</i>, curiosidade ou Raio-X de faixa\n"
    "• 🎧 <b>Sexta (17h):</b> check-in de mood pra sua seleção musical da semana\n\n"
    "<b>O que você pode pedir a qualquer hora:</b>\n"
    "• <code>/album Nome do Álbum - Grupo</code> — explorar faixa a faixa com capa, produção, instrumental, letra e coreografia\n"
    "• <code>/estante</code> — ver seus álbuns explorados e retomar de onde parou\n"
    "• <code>/faixa Música - Grupo</code> — Raio-X completo de uma música específica\n"
    "• <code>/selcas [grupo]</code> — selcas novas, traduções de Bubble e interações divertidas (foto direto aqui!)\n"
    "• <code>/stages [grupo]</code> — performances e stages recentes de girl groups no YouTube (Gayo, Music Bank, Inkigayo, Studio Choom...)\n"
    "• <code>/calendario</code> — agenda de próximos comebacks e debuts de girl groups\n"
    "• <code>/mood</code> — escolher entre 10 moods com botões pra montar sua playlist\n"
    "• <code>/playlist sua descrição</code> — descrever exatamente a vibe que você quer ouvir\n"
    "• <code>/coluna [tema]</code> · <code>/curiosidade [grupo]</code> · <code>/buzz</code> · <code>/descobrir</code>\n"
    "• <code>/edicao</code> · <code>/status</code> · <code>/fav Nome</code> · <code>/mute Nome</code> · <code>/listgroups</code>\n\n"
    "💬 E pode conversar comigo normalmente aqui no chat — inclusive no meio de um <code>/album</code> "
    "(ex: <i>\"é um saxofone no refrão?\"</i> ou <i>\"próxima faixa\"</i>)! "
    "<i>(Mensagens livres são processadas via API do Google Gemini.)</i>"
)


def _get_local_now(tz_name="America/Sao_Paulo"):
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(tz_name))
    except Exception:
        return datetime.now(timezone(timedelta(hours=-3)))


def _get_updates(offset):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        return []
    url = f"{TELEGRAM_API_BASE}/bot{token}/getUpdates"
    params = {"timeout": 0}
    if offset is not None:
        params["offset"] = offset
    try:
        resp = get_http_session().get(url, params=params, timeout=(5, 10))
        if resp.status_code == 409:
            return []
        resp.raise_for_status()
        return resp.json().get("result", [])
    except Exception as exc:
        print(f"[telegram_commands] erro ao buscar updates: {safe_error_summary(exc)}")
        return []


def _load_bot_file():
    if GROUPS_BOT_PATH.replace("\\", "/").lstrip("./") == "config/groups_bot.yaml" and is_gist_sync_enabled():
        remote_yaml = load_gist_text("groups_bot.yaml")
        if remote_yaml is not None:
            try:
                parsed = yaml.safe_load(remote_yaml) or {}
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    if not os.path.exists(GROUPS_BOT_PATH):
        return {}
    with open(GROUPS_BOT_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _save_bot_file(data):
    os.makedirs(os.path.dirname(GROUPS_BOT_PATH) or ".", exist_ok=True)
    dumped = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    with open(GROUPS_BOT_PATH, "w", encoding="utf-8") as f:
        f.write(dumped)
    if GROUPS_BOT_PATH.replace("\\", "/").lstrip("./") == "config/groups_bot.yaml" and is_gist_sync_enabled():
        save_gist_text("groups_bot.yaml", dumped)


def _load_bot_groups():
    return list(_load_bot_file().get("groups", []) or [])


def _save_bot_groups(groups):
    data = _load_bot_file()
    data["groups"] = groups
    _save_bot_file(data)


def _load_bot_muted():
    return list(_load_bot_file().get("muted_groups", []) or [])


def _save_bot_muted(muted):
    data = _load_bot_file()
    data["muted_groups"] = muted
    _save_bot_file(data)


def _record_taste(state, note):
    if state is None or not note:
        return
    profile = state.setdefault("taste_profile", [])
    clean = str(note).strip()[:120]
    if clean and clean not in profile:
        profile.append(clean)
    state["taste_profile"] = profile[-MAX_TASTE_NOTES:]


def _record_editorial_topic(state, html_text):
    if state is None or not html_text:
        return
    first_line = html_text.split("\n", 1)[0].strip()[:120]
    topics = state.setdefault("recent_editorial_topics", [])
    if first_line:
        topics.append(first_line)
    state["recent_editorial_topics"] = topics[-MAX_EDITORIAL_TOPICS:]


def _append_chat_turn(state, user_text, model_text):
    if state is None:
        return
    history = state.setdefault("chat_history", [])
    if user_text:
        history.append({"role": "user", "text": str(user_text)[:900]})
    if model_text:
        history.append({"role": "model", "text": str(model_text)[:900]})
    state["chat_history"] = history[-MAX_CHAT_HISTORY:]


def _record_recommended_tracks(state, tracks):
    if state is None or not tracks:
        return
    recent = state.setdefault("recent_recommended_tracks", [])
    existing_lower = {t.lower() for t in recent}
    for tr in tracks:
        if tr and tr.lower() not in existing_lower:
            recent.append(tr)
            existing_lower.add(tr.lower())
    state["recent_recommended_tracks"] = recent[-40:]


def _active_fav_names(groups):
    return [g.get("name") for g in (groups or []) if g.get("name") and not g.get("paused")]


def _check_and_record_chat_rate_limit(state):
    if state is None:
        return True
    now = time.time()
    cutoff = now - FREE_CHAT_WINDOW_SECONDS
    timestamps = [ts for ts in (state.get("chat_rate_limit") or []) if isinstance(ts, (int, float)) and ts >= cutoff]
    if len(timestamps) >= FREE_CHAT_MAX_CALLS:
        state["chat_rate_limit"] = timestamps
        return False
    timestamps.append(now)
    state["chat_rate_limit"] = timestamps
    return True


def _add_group(name):
    name = sanitize_group_name(name)
    if not name:
        return "Nome inválido — use até 80 caracteres sem quebras de linha, ex: <code>/fav IVE</code>."
    if any(normalize_group_name(g.get("name", "")) == normalize_group_name(name) for g in load_config()):
        return f"<b>{esc(name)}</b> já está nos seus favoritos."

    youtube_channel_id = find_channel_id(name)
    itunes_artist_id = find_artist_id(name)

    groups = _load_bot_groups()
    groups.append(
        {
            "name": name,
            "youtube_channel_ids": [youtube_channel_id] if youtube_channel_id else [],
            "itunes_artist_ids": [itunes_artist_id] if itunes_artist_id else [],
            "google_news_query": f"{name} kpop",
        }
    )
    _save_bot_groups(groups)

    yt_status = "encontrado ✅" if youtube_channel_id else "não encontrado"
    it_status = "encontrado ✅" if itunes_artist_id else "não encontrado"
    return (
        f"💖 <b>{esc(name)}</b> adicionado aos seus favoritos!\n"
        f"• YouTube: {yt_status}\n"
        f"• Apple Music/iTunes: {it_status}\n"
        f"Agora eu acompanho os vídeos e lançamentos desse girl group bem de perto."
    )


def _remove_group(name):
    name = sanitize_group_name(name)
    if not name:
        return "Nome inválido — informe o nome do grupo, ex: <code>/unfav IVE</code>."
    target = normalize_group_name(name)
    groups = _load_bot_groups()
    matched = [g for g in groups if normalize_group_name(g.get("name", "")) == target]
    if not matched:
        if any(normalize_group_name(g.get("name", "")) == target for g in load_config()):
            return (
                f"<b>{esc(name)}</b> está em <code>{CURATED_GROUPS_PATH}</code> (manual) — "
                f"pra remover, edite direto esse arquivo. Se quiser só parar de ver no Radar, use <code>/mute {esc(name)}</code>."
            )
        return f"<b>{esc(name)}</b> não estava nos seus favoritos."

    remaining = [g for g in groups if normalize_group_name(g.get("name", "")) != target]
    _save_bot_groups(remaining)
    return (
        f"<b>{esc(name)}</b> removido dos seus favoritos. "
        f"Se não quiser ver nem no Radar Geral, manda <code>/mute {esc(name)}</code>."
    )


def _mute_group(name):
    name = sanitize_group_name(name)
    if not name:
        return "Me diz um nome válido (até 80 caracteres) pra silenciar, ex: <code>/mute NomeDoGrupo</code>."
    target = normalize_group_name(name)

    all_muted = load_muted_groups()
    if any(normalize_group_name(m) == target for m in all_muted):
        return f"<b>{esc(name)}</b> já estava silenciado."

    bot_muted = _load_bot_muted()
    bot_muted.append(name)
    _save_bot_muted(bot_muted)
    return (
        f"🔕 Combinado! Silenciei <b>{esc(name)}</b> — não vou mais te mandar nada desse grupo.\n"
        f"Se mudar de ideia depois, é só mandar <code>/unmute {esc(name)}</code>."
    )


def _unmute_group(name):
    name = sanitize_group_name(name)
    if not name:
        return "Nome inválido — informe o grupo, ex: <code>/unmute NomeDoGrupo</code>."
    target = normalize_group_name(name)
    bot_muted = _load_bot_muted()
    remaining = [m for m in bot_muted if normalize_group_name(m) != target]
    if len(remaining) == len(bot_muted):
        return f"<b>{esc(name)}</b> não estava na sua lista de silenciados."

    _save_bot_muted(remaining)
    return f"🔔 Pronto! <b>{esc(name)}</b> voltou a aparecer normalmente no Radar."


def _list_muted():
    muted = load_muted_groups()
    if not muted:
        return "Você não tem nenhum grupo silenciado no momento. Pra silenciar algum, manda <code>/mute NomeDoGrupo</code>."
    lines = "\n".join(f"• {esc(m)}" for m in muted)
    return f"🔕 <b>Grupos silenciados ({len(muted)}):</b>\n{lines}"


def _set_paused(name, paused):
    name = sanitize_group_name(name)
    if not name:
        return "Nome inválido — informe o nome do grupo."
    target = normalize_group_name(name)
    groups = _load_bot_groups()
    matched = next((g for g in groups if normalize_group_name(g.get("name", "")) == target), None)

    if matched is None:
        if any(normalize_group_name(g.get("name", "")) == target for g in load_config()):
            return (
                f"<b>{esc(name)}</b> está em <code>{CURATED_GROUPS_PATH}</code> (manual) — "
                f'edite o campo "paused" direto no arquivo pra pausar/reativar.'
            )
        return f"<b>{esc(name)}</b> não está configurado nos seus favoritos."

    if matched.get("paused", False) == paused:
        estado = "já estava pausado" if paused else "já estava ativo"
        return f"<b>{esc(name)}</b> {estado}."

    matched["paused"] = paused
    _save_bot_groups(groups)
    return f'<b>{esc(name)}</b> {"pausado ⏸️" if paused else "reativado ▶️"}.'


def _list_groups():
    groups, muted, settings = load_all_config()

    parts = []
    radar_status = "ativo (estritamente girl groups, zero boy groups)" if settings.get("radar_enabled", True) else "desativado"
    parts.append(f"📡 <b>Radar Geral:</b> {radar_status}")

    if groups:
        bot_names = {normalize_group_name(g.get("name", "")) for g in _load_bot_groups()}
        lines = []
        for group in groups:
            name = group.get("name", "sem nome")
            origem = "via bot" if normalize_group_name(name) in bot_names else "manual"
            status = ", pausado" if group.get("paused") else ""
            lines.append(f"• {esc(name)} <i>({origem}{status})</i>")
        parts.append(f"💖 <b>Favoritos ({len(groups)}):</b>\n" + "\n".join(lines))
    else:
        parts.append("💖 <b>Favoritos:</b> nenhum ainda (use <code>/fav Nome</code> pra acompanhar YouTube e lançamentos de perto)")

    if muted:
        parts.append(f"🔕 <b>Silenciados ({len(muted)}):</b> " + ", ".join(esc(m) for m in muted))

    return "\n\n".join(parts)


def _send_edition_now(state=None):
    st = state if state is not None else load_full_state()
    pending_raw = st.get("pending_edition") or []
    if not pending_raw:
        return (
            "Ainda não tem novidades acumuladas pra próxima edição! "
            "Se quiser ler algo agora, escolhe uma opção aqui embaixo 👇",
            editorial_action_keyboard(),
        )

    _, muted, settings = load_all_config()
    muted_set = build_muted_set(muted)
    items = [
        it for it in (UpdateItem.from_dict(d) for d in pending_raw)
        if not (it.group and is_group_muted(it.group, muted_set))
    ]
    if not items:
        if state is not None:
            state["pending_edition"] = []
        return (
            "Ainda não tem novidades acumuladas pra próxima edição!",
            editorial_action_keyboard(),
        )

    now = _get_local_now(settings.get("timezone", "America/Sao_Paulo"))
    date_label = now.strftime("%d/%m")
    period = "almoco" if now.hour < 17 else "noite"

    html_text = compose_daily_edition(items, period=period, date_label=date_label)
    if not html_text:
        html_text = format_edition_fallback(items, period=period, date_label=date_label)

    if state is not None:
        now_ts = time.time()
        log = state.setdefault("activity_log", [])
        weekly_root = state.setdefault("weekly_counts", {})
        for it in items:
            log.append(
                {
                    "ts": now_ts,
                    "group": it.group,
                    "kind": it.kind,
                    "source": it.source,
                    "brief": it.brief_text(),
                    "url": it.url,
                    "text": it.brief_text(),
                }
            )
            grp = it.group or "Girl Groups"
            bucket = weekly_root.setdefault(grp, {})
            bucket[it.source] = bucket.get(it.source, 0) + 1
        state["pending_edition"] = []

    return html_text, edition_action_keyboard()


def _mood_prompt():
    text = (
        "🎧 <b>Como tá o seu mood hoje?</b>\n\n"
        "Escolhe uma vibe aqui embaixo que eu monto na hora uma seleção de "
        "<b>girl groups</b> sob medida — ou clica em <i>Descrever minha vibe</i> "
        "pra me contar em detalhes o estilo de playlist que você quer!"
    )
    return text, mood_selector_keyboard()


def _playlist_command(description, state=None):
    if not is_enabled():
        return "Pra montar playlists personalizadas preciso da variável <code>GEMINI_API_KEY</code> configurada."

    if not description or not description.strip():
        if state is not None:
            state["pending_input"] = "playlist_description"
        return _mood_prompt()

    st = state if state is not None else load_full_state()
    if not _check_and_record_chat_rate_limit(st):
        return "Calma que eu fui rapidinha demais 😅 — espera uns minutinhos antes do próximo pedido!"

    desc = description.strip()[:MAX_QUESTION_LEN]
    groups, muted, _ = load_all_config()
    favs = _active_fav_names(groups)
    taste = st.get("taste_profile") or []
    recent_tracks = st.get("recent_recommended_tracks") or []

    res = generate_mood_playlist(
        desc,
        favorite_groups=favs,
        muted_groups=muted,
        taste_profile=taste,
        recent_tracks=recent_tracks,
    )
    if isinstance(res, tuple):
        text, tracks = res
    else:
        text, tracks = res, []

    if not text:
        return "Não consegui montar sua playlist agora, tenta de novo já já!"

    _record_taste(st, f"playlist: {desc[:90]}")
    _record_recommended_tracks(st, tracks)
    _append_chat_turn(st, f"Quero uma playlist com essa vibe: {desc}", text)
    return text, editorial_action_keyboard()


def _column_command(topic, state=None):
    if not is_enabled():
        return "Pra escrever colunas preciso da variável <code>GEMINI_API_KEY</code> configurada."

    st = state if state is not None else load_full_state()
    if not _check_and_record_chat_rate_limit(st):
        return "Espera uns minutinhos antes de pedir outra coluna pra eu não estourar minha cota!"

    groups, muted, _ = load_all_config()
    favs = _active_fav_names(groups)
    recent_topics = st.get("recent_editorial_topics") or []
    clean_topic = topic.strip()[:200] if topic else None

    text = generate_kpop_column(
        topic=clean_topic,
        favorite_groups=favs,
        muted_groups=muted,
        recent_topics=recent_topics,
    )
    if not text:
        return "Não consegui escrever a coluna agora, tenta de novo daqui a pouquinho!"

    _record_editorial_topic(st, text)
    _append_chat_turn(st, f"Me escreve uma coluna{f' sobre {clean_topic}' if clean_topic else ''}", text)
    return text, editorial_action_keyboard()


def _curiosity_command(group_hint, state=None):
    if not is_enabled():
        return "Pra contar curiosidades preciso da variável <code>GEMINI_API_KEY</code> configurada."

    st = state if state is not None else load_full_state()
    if not _check_and_record_chat_rate_limit(st):
        return "Espera uns minutinhos antes de pedir outra curiosidade!"

    groups, muted, _ = load_all_config()
    favs = _active_fav_names(groups)
    recent_topics = st.get("recent_editorial_topics") or []
    clean_hint = sanitize_group_name(group_hint) if group_hint else None

    text = generate_idol_curiosity(
        group_hint=clean_hint,
        favorite_groups=favs,
        muted_groups=muted,
        recent_topics=recent_topics,
    )
    if not text:
        return "Não consegui puxar uma curiosidade agora, tenta de novo já já!"

    _record_editorial_topic(st, text)
    _append_chat_turn(st, f"Me conta uma curiosidade{f' sobre {clean_hint}' if clean_hint else ''}", text)
    return text, editorial_action_keyboard()


def _buzz_command(state=None):
    if not is_enabled():
        return "Pra pesquisar o que tá em alta preciso da variável <code>GEMINI_API_KEY</code> configurada."

    st = state if state is not None else load_full_state()
    if not _check_and_record_chat_rate_limit(st):
        return "Espera uns minutinhos antes de pesquisar de novo!"

    groups, muted, _ = load_all_config()
    favs = _active_fav_names(groups)
    text = generate_gg_twitter_buzz(favorite_groups=favs, muted_groups=muted)
    if not text:
        return "Não consegui consultar o que tá em alta agora, tenta de novo já já!"

    _append_chat_turn(st, "O que está em alta na bolha de girl groups?", text)
    return text, edition_action_keyboard()


def _discover_command(state=None):
    if not is_enabled():
        return "Pra sugerir novos girl groups preciso da variável <code>GEMINI_API_KEY</code> configurada."

    st = state if state is not None else load_full_state()
    if not _check_and_record_chat_rate_limit(st):
        return "Espera uns minutinhos antes de pedir mais recomendações!"

    groups, muted, _ = load_all_config()
    favs = _active_fav_names(groups)
    taste = st.get("taste_profile") or []

    text = generate_group_discovery(favorite_groups=favs, muted_groups=muted, taste_profile=taste)
    if not text:
        return "Não consegui gerar sugestões agora, tenta de novo mais tarde!"

    _append_chat_turn(st, "Me sugere novos girl groups pra explorar", text)
    return text, editorial_action_keyboard()


def _record_album_shelf(state, album_name, track_number):
    if state is None or not album_name:
        return
    shelf = state.setdefault("album_shelf", [])
    norm = album_name.strip().lower()
    shelf = [e for e in shelf if str(e.get("album") or "").strip().lower() != norm]
    shelf.insert(0, {"album": album_name.strip(), "last_track": int(track_number), "updated_at": time.time()})
    state["album_shelf"] = shelf[:15]


def _shelf_command(state=None):
    st = state if state is not None else load_full_state()
    shelf = st.get("album_shelf") or []
    if not shelf:
        return (
            "💿 <b>Sua Estante de Álbuns</b> ainda está vazia!\n\n"
            "Mande <code>/album REBOOT - Wonder Girls</code> (ou qualquer disco de girl group/solista) "
            "que eu vou guardando aqui cada álbum que a gente explorar juntas e a faixa onde você parou."
        )

    lines = ["💿 <b>Sua Estante de Álbuns</b>\n"]
    for idx, entry in enumerate(shelf[:10], 1):
        alb = esc(entry.get("album") or "")
        trk = int(entry.get("last_track") or 1)
        lines.append(f"{idx}. <b>{alb}</b> — parou na Faixa {trk}")
    lines.append("\nClica em qualquer álbum aqui embaixo pra continuar de onde parou:")
    return "\n".join(lines), shelf_keyboard(shelf)


def _status_command(state=None):
    """Painel real de transparência da Sora: mostra Gist/memória, fila da
    próxima edição, calendário, favoritos, persona ativa e saúde das fontes."""
    st = state if state is not None else load_full_state()
    groups, muted, settings = load_all_config()
    fav_names = _active_fav_names(groups)

    gist_ok = is_gist_sync_enabled()
    gist_line = (
        "✅ <b>Gist privado conectado</b> (memória + favoritos sincronizados)"
        if gist_ok
        else "⚠️ <b>Só disco local</b> (configure STATE_GIST_ID + STATE_GIST_TOKEN)"
    )

    chat_turns = len(st.get("chat_history") or [])
    taste_cnt = len(st.get("taste_profile") or [])
    shelf_cnt = len(st.get("album_shelf") or [])
    pending_cnt = len(st.get("pending_edition") or [])
    last_slot = st.get("last_edition_slot") or "nenhuma ainda"
    last_ed_date = st.get("last_editorial_date") or "nenhuma ainda"

    cal_entries = st.get("comeback_calendar") or []
    next_cb = ""
    if cal_entries:
        nxt = cal_entries[0]
        next_cb = f" (próximo: <b>{esc(nxt.get('group') or '')}</b> em {esc(nxt.get('date') or '')})"

    health = st.get("source_health") or {}
    failing = [
        f"{esc(k)} ({v.get('fail_count')}x)"
        for k, v in health.items()
        if isinstance(v, dict) and (v.get("fail_count") or 0) > 0
    ]
    health_line = "✅ Todas as fontes saudáveis" if not failing else "⚠️ Falhas recentes: " + ", ".join(failing[:4])

    hours = settings.get("edition_hours") or [12, 20]
    hours_str = "h / ".join(str(h) for h in hours) + "h BRT"
    fav_str = ", ".join(esc(f) for f in fav_names[:8]) if fav_names else "(todos via Radar Geral)"
    muted_str = ", ".join(esc(m) for m in (muted or [])[:8]) if muted else "(nenhum)"

    return (
        "🩺 <b>Status da Sora</b>\n\n"
        f"💾 <b>Persistência:</b> {gist_line}\n"
        f"🧠 <b>Memória ativa:</b> {chat_turns} turnos recentes · {taste_cnt} gostos salvos · {shelf_cnt} álbum(ns) na estante\n"
        f"📡 <b>Fila da próxima edição ({hours_str}):</b> {pending_cnt} novidade(s) · última edição: <i>{esc(last_slot)}</i> · última pílula noturna: <i>{esc(last_ed_date)}</i>\n"
        f"🗓️ <b>Calendário:</b> {len(cal_entries)} comeback(s)/debut(s) salvo(s){next_cb}\n"
        f"💖 <b>Favoritos:</b> {fav_str}\n"
        f"🔇 <b>Silenciados:</b> {muted_str}\n"
        f"🎭 <b>Persona:</b> <code>{esc(get_persona_source())}</code>\n"
        f"🔌 <b>Fontes:</b> {health_line}"
    )


def _calendar_command(state=None):
    st = state if state is not None else load_full_state()
    _, muted, _ = load_all_config()
    return format_calendar_view(st, muted_groups=muted, live_fallback=True), edition_action_keyboard()


def _stages_command(group_filter, state=None):
    groups, muted, _ = load_all_config()
    clean_filter = sanitize_group_name(group_filter) if group_filter else None
    items = fetch_recent_gg_stages(
        favorite_groups=groups,
        muted_groups=muted,
        group_filter=clean_filter,
        max_items=8,
        max_age_days=7,
    )
    if not items:
        alvo = f" de <b>{esc(clean_filter)}</b>" if clean_filter else ""
        return (
            f"🎬 Não encontrei performances novas{alvo} nos últimos 7 dias nos canais de music shows. "
            "Tenta sem filtro (<code>/stages</code>) ou outro grupo!"
        )
    header = (
        f"🎬 <b>Performances & Stages recentes • {esc(clean_filter)}</b>\n"
        if clean_filter
        else "🎬 <b>Performances & Stages recentes de Girl Groups</b>\n"
    )
    lines = [header]
    for it in items:
        src = esc(it.source_name or "YouTube")
        lines.append(f'• <b>{esc(it.group)}</b> — {esc(it.title)} (<a href="{esc(it.url)}">{src}</a>)')
    return "\n".join(lines), edition_action_keyboard()


def _selcas_command(group_filter, state=None):
    st = state if state is not None else load_full_state()
    groups, muted, _ = load_all_config()
    clean_filter = sanitize_group_name(group_filter) if group_filter else None

    items = fetch_fresh_selcas(
        state=st,
        favorite_groups=groups,
        muted_groups=muted,
        group_filter=clean_filter,
        max_items=2,
        mark_seen=False,
    )
    if not items:
        alvo = f" de <b>{esc(clean_filter)}</b>" if clean_filter else ""
        return (
            f"📸 Não encontrei selcas novas ou atualizações de Bubble{alvo} nas últimas 48h agora. "
            "Tenta de novo mais tarde ou especifica outro grupo (ex: <code>/selcas IVE</code>)!"
        )

    # registra na memória do chat as selcas enviadas (com data original) pra responder perguntas de acompanhamento!
    mem_lines = []
    for it in items:
        ts_val = float(it.get("published_ts") or 0.0)
        d_str = datetime.fromtimestamp(ts_val, tz=timezone(timedelta(hours=-3))).strftime("%d/%m/%Y") if ts_val else "recente"
        mem_lines.append(f"[{d_str}] {it.get('group', '')}: {it.get('title', '')[:120]}")
    _append_chat_turn(
        st,
        f"/selcas {clean_filter}".strip() if clean_filter else "/selcas",
        "Enviei estas selcas/atualizações: " + " | ".join(mem_lines),
    )

    has_telegram = bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))
    if has_telegram:
        for it in items:
            if it.get("image_url"):
                send_telegram_photo(it["image_url"], it["caption"], parse_mode="HTML")
            else:
                send_telegram_message(it["caption"], parse_mode="HTML", disable_web_page_preview=True)
        return None

    # modo terminal (cli_chat.py): devolve as legendas + indicação de foto encontrada
    blocks = []
    for it in items:
        photo_note = "\n<i>[📸 foto direta pronta pro Telegram]</i>" if it.get("image_url") else ""
        blocks.append(it["caption"] + photo_note)
    return "\n\n".join(blocks), editorial_action_keyboard()


def _album_command(album_query, state=None, track_number=1, focus=None):
    if not is_enabled():
        return "Pra fazer Raio-X de álbuns preciso da variável <code>GEMINI_API_KEY</code> configurada."

    st = state if state is not None else load_full_state()
    if not album_query or not album_query.strip():
        st["pending_input"] = "album_name"
        return (
            "💿 <b>Bora dissecar um álbum faixa a faixa!</b>\n\n"
            "Me manda o nome do álbum e do girl group/solista (ex: <i>REBOOT - Wonder Girls</i>, "
            "<i>Miniskirt - AOA</i>, <i>Palette - IU</i>) que eu começo pela <b>Faixa 1</b> contando "
            "quem compôs, o segredo do instrumental e o significado da letra!",
            None,
        )

    if not _check_and_record_chat_rate_limit(st):
        return "Calma que eu fui rapidinha demais 😅 — espera uns minutinhos antes de avançar!"

    clean_album = album_query.strip()[:140]
    text = generate_album_track_deep_dive(clean_album, track_number=track_number, focus=focus)
    if not text:
        return "Não consegui puxar o Raio-X dessa faixa agora, tenta de novo já já!"

    # na Faixa 1, busca e envia a capa do álbum em alta resolução (600x600) no Telegram!
    if track_number == 1 and not focus and os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        art_url = find_album_artwork(clean_album)
        if art_url:
            send_telegram_photo(
                art_url,
                f"💿 <b>{esc(clean_album)}</b> — abrindo o Raio-X pela Faixa 1...",
                parse_mode="HTML",
            )

    st["album_session"] = {"album": clean_album, "track_number": track_number}
    _record_album_shelf(st, clean_album, track_number)
    _record_taste(st, f"álbum: {clean_album[:80]}")
    _append_chat_turn(
        st,
        f"Raio-X de {clean_album} (Faixa {track_number}{f' - {focus}' if focus else ''})",
        text,
    )
    return text, album_session_keyboard()


def _track_command(song_query, state=None):
    if not is_enabled():
        return "Pra fazer Raio-X de músicas preciso da variável <code>GEMINI_API_KEY</code> configurada."

    st = state if state is not None else load_full_state()
    if not _check_and_record_chat_rate_limit(st):
        return "Espera uns minutinhos antes de pedir outro Raio-X!"

    clean_song = song_query.strip()[:160]
    text = generate_song_deep_dive(clean_song)
    if not text:
        return "Não consegui puxar o Raio-X dessa música agora, tenta de novo já já!"

    _record_taste(st, f"faixa: {clean_song[:80]}")
    _append_chat_turn(st, f"Raio-X da música {clean_song}", text)
    return text, editorial_action_keyboard()


def _manage_group_action(action, group_name):
    if action == "mute":
        return _mute_group(group_name)
    if action == "unmute":
        return _unmute_group(group_name)
    if action == "favorite":
        return _add_group(group_name)
    if action == "unfavorite":
        return _remove_group(group_name)
    return "Ação desconhecida."


def _ask(question, state=None, on_tool_call=None):
    """Conversa livre agêntica com a Sora: decide sozinha quando consultar
    catálogo iTunes, Wikipedia, notícias recentes, salvar gosto ou gerenciar
    favoritos/silenciados."""
    if not is_enabled():
        return "Pra conversar comigo por IA, configure a variável <code>GEMINI_API_KEY</code>."

    cleaned_q = (question or "").strip()
    if not cleaned_q:
        return "Me manda sua mensagem que eu respondo!"
    if len(cleaned_q) > MAX_QUESTION_LEN:
        cleaned_q = cleaned_q[:MAX_QUESTION_LEN]

    st = state if state is not None else load_full_state()

    # fluxos guiados pendentes (playlist personalizada ou escolha de álbum)
    pending_mode = st.get("pending_input")
    if pending_mode == "playlist_description":
        st.pop("pending_input", None)
        return _playlist_command(cleaned_q, state=st)
    if pending_mode == "album_name":
        st.pop("pending_input", None)
        cleaned_album = re.sub(
            r"^(?:quero(?:\s+o)?|pode\s+ser(?:\s+o)?|vamos\s+(?:de|pro|para\s+o)|faz\s+(?:do|de))\s+",
            "",
            cleaned_q,
            flags=re.IGNORECASE,
        ).strip()
        return _album_command(cleaned_album or cleaned_q, state=st, track_number=1)

    # atalho natural: se está no meio de um /album e digitou "próxima faixa", avança!
    album_sess = st.get("album_session")
    if isinstance(album_sess, dict) and album_sess.get("album") and NEXT_TRACK_SHORTCUT_RE.match(cleaned_q):
        next_num = int(album_sess.get("track_number") or 1) + 1
        return _album_command(album_sess["album"], state=st, track_number=next_num)

    # roteamento natural: "raio x do album ..." ou "raio x da música ..." dispara o modo aprofundado!
    m_alb = NATURAL_ALBUM_RE.search(cleaned_q)
    if m_alb:
        return _album_command(m_alb.group(1).strip(), state=st, track_number=1)
    m_trk = NATURAL_TRACK_RE.search(cleaned_q)
    if m_trk:
        return _track_command(m_trk.group(1).strip(), state=st)

    if not _check_and_record_chat_rate_limit(st):
        return "Calma que eu fui rapidinha demais 😅 — espera uns minutinhos antes de mandar outra mensagem pra eu não estourar minha cota!"

    groups, muted, _ = load_all_config()
    favs = _active_fav_names(groups)

    answer = run_sora_agent(
        cleaned_q,
        state=st,
        favorite_groups=favs,
        muted_groups=muted,
        group_manager=_manage_group_action,
        on_tool_call=on_tool_call,
    )
    if not answer:
        return "Não consegui responder agora, tenta de novo daqui a pouquinho!"

    _append_chat_turn(st, cleaned_q, answer)
    return (answer, album_session_keyboard()) if (isinstance(album_sess, dict) and album_sess.get("album")) else answer


def _normalize_result(result):
    """Converte retorno `str | tuple[str, dict] | None` em `(text, reply_markup)`."""
    if result is None:
        return None, None
    if isinstance(result, tuple):
        return result[0], result[1]
    return result, None


COMMANDS = [
    (HELP_RE, lambda m, st: (HELP_TEXT, edition_action_keyboard())),
    (STATUS_RE, lambda m, st: _status_command(st)),
    (LIST_GROUPS_RE, lambda m, st: _list_groups()),
    (LIST_MUTED_RE, lambda m, st: _list_muted()),
    (EDITION_NOW_RE, lambda m, st: _send_edition_now(st)),
    (MOOD_RE, lambda m, st: _playlist_command(m.group(1).strip(), st) if (m.group(1) and m.group(1).strip()) else _mood_prompt()),
    (PLAYLIST_RE, lambda m, st: _playlist_command(m.group(1) if m.group(1) else "", st)),
    (ALBUM_RE, lambda m, st: _album_command(m.group(1) if m.group(1) else "", st)),
    (SHELF_RE, lambda m, st: _shelf_command(st)),
    (CALENDAR_RE, lambda m, st: _calendar_command(st)),
    (SELCAS_RE, lambda m, st: _selcas_command(m.group(1) if m.group(1) else "", st)),
    (STAGES_RE, lambda m, st: _stages_command(m.group(1) if m.group(1) else "", st)),
    (TRACK_RE, lambda m, st: _track_command(m.group(1).strip(), st)),
    (COLUMN_RE, lambda m, st: _column_command(m.group(1) if m.group(1) else "", st)),
    (CURIOSITY_RE, lambda m, st: _curiosity_command(m.group(1) if m.group(1) else "", st)),
    (BUZZ_RE, lambda m, st: _buzz_command(st)),
    (DISCOVER_RE, lambda m, st: _discover_command(st)),
    (ASK_RE, lambda m, st: _ask(m.group(1).strip(), st)),
    (ADD_GROUP_RE, lambda m, st: _add_group(m.group(1).strip())),
    (REMOVE_GROUP_RE, lambda m, st: _remove_group(m.group(1).strip())),
    (MUTE_GROUP_RE, lambda m, st: _mute_group(m.group(1).strip())),
    (UNMUTE_GROUP_RE, lambda m, st: _unmute_group(m.group(1).strip())),
    (PAUSE_GROUP_RE, lambda m, st: _set_paused(m.group(1).strip(), True)),
    (RESUME_GROUP_RE, lambda m, st: _set_paused(m.group(1).strip(), False)),
]


def handle_callback_query(callback_data, state=None):
    """Processa cliques em botões inline (`mood:*`, `album:*` e `action:*`).
    Retorna `(texto_html, reply_markup)`."""
    data = (callback_data or "").strip()
    if not data:
        return None, None

    if data.startswith("mood:"):
        mood_key = data.split(":", 1)[1].strip().lower()
        if mood_key == "custom":
            if state is not None:
                state["pending_input"] = "playlist_description"
            return (
                "🎨 <b>Adoro!</b> Me descreve com calma a vibe da playlist que você quer — "
                "pode falar de estilo musical, clima, grupos de referência, vocais ou o que você vai estar fazendo "
                "(ex: <i>\"synthwave noturno com vocais fortes pra trabalhar à noite\"</i>). "
                "A sua próxima mensagem aqui já vira sua playlist!",
                None,
            )
        if mood_key in MOOD_LABELS:
            if state is not None:
                state.pop("pending_input", None)
            return _normalize_result(_playlist_command(mood_key, state=state))

    if data.startswith("album:"):
        action = data.split(":", 1)[1].strip().lower()
        if action == "change":
            return _normalize_result(_album_command("", state=state))
        sess = (state or {}).get("album_session")
        if not isinstance(sess, dict) or not sess.get("album"):
            return _normalize_result(_album_command("", state=state))
        cur_num = int(sess.get("track_number") or 1)
        if action == "next":
            return _normalize_result(_album_command(sess["album"], state=state, track_number=cur_num + 1))
        if action == "instrumental":
            return _normalize_result(_album_command(sess["album"], state=state, track_number=cur_num, focus="instrumental"))
        if action == "lyrics":
            return _normalize_result(_album_command(sess["album"], state=state, track_number=cur_num, focus="lyrics"))
        if action == "choreo":
            return _normalize_result(_album_command(sess["album"], state=state, track_number=cur_num, focus="choreo"))

    if data.startswith("shelf:resume:"):
        idx_str = data.split(":", 2)[2].strip()
        shelf = (state or {}).get("album_shelf") or []
        if idx_str.isdigit() and 0 <= int(idx_str) < len(shelf):
            entry = shelf[int(idx_str)]
            next_trk = int(entry.get("last_track") or 1) + 1
            return _normalize_result(_album_command(entry["album"], state=state, track_number=next_trk))
        return _normalize_result(_shelf_command(state=state))

    if data == "feedback:like":
        last_model = ""
        for turn in reversed((state or {}).get("chat_history") or []):
            if turn.get("role") == "model":
                last_model = (turn.get("text") or "").split("\n", 1)[0][:90]
                break
        if last_model:
            _record_taste(state, f"curtiu: {last_model}")
        return "❤️ Anotado no seu perfil musical! Vou puxar mais recomendações e temas nessa linha.", None

    if data == "feedback:dislike":
        last_model = ""
        for turn in reversed((state or {}).get("chat_history") or []):
            if turn.get("role") == "model":
                last_model = (turn.get("text") or "").split("\n", 1)[0][:90]
                break
        if state is not None and last_model:
            disliked = state.setdefault("disliked_vibes", [])
            disliked.append(last_model)
            state["disliked_vibes"] = disliked[-10:]
        return "👍 Combinado, anotei que não faz muito seu estilo — vou calibrar as próximas seleções!", None

    if data == "action:album":
        return _normalize_result(_album_command("", state=state))
    if data == "action:selcas":
        return _normalize_result(_selcas_command("", state=state))
    if data == "action:mood":
        return _mood_prompt()
    if data == "action:coluna":
        return _normalize_result(_column_command("", state=state))
    if data == "action:curiosidade":
        return _normalize_result(_curiosity_command("", state=state))
    if data == "action:buzz":
        return _normalize_result(_buzz_command(state=state))
    if data == "action:descobrir":
        return _normalize_result(_discover_command(state=state))

    return None, None


def _dispatch_command_with_markup(text, state=None, allow_free_chat=False, on_tool_call=None):
    cleaned = (text or "").strip()
    if not cleaned:
        return None, None

    for pattern, handler in COMMANDS:
        match = pattern.match(cleaned)
        if not match:
            continue
        try:
            return _normalize_result(handler(match, state))
        except Exception as exc:
            err_summary = safe_error_summary(exc)
            print(f"[telegram_commands] erro ao processar comando: {err_summary}")
            return "Ops, deu um errinho ao processar esse comando. Tenta de novo já já!", None

    if allow_free_chat and not cleaned.startswith("/"):
        try:
            return _normalize_result(_ask(cleaned, state, on_tool_call=on_tool_call))
        except Exception as exc:
            err_summary = safe_error_summary(exc)
            print(f"[telegram_commands] erro no chat livre: {err_summary}")
            return "Ops, deu um errinho aqui. Tenta mandar de novo já já!", None

    if allow_free_chat and cleaned.startswith("/"):
        return (
            "Não reconheci esse comando — manda <code>/help</code> pra ver tudo que eu faço, "
            "ou pode me escrever normal sem a barra!",
            edition_action_keyboard(),
        )

    return None, None


def _dispatch_command(text, state=None, allow_free_chat=False):
    """Wrapper compatível que retorna apenas o texto de resposta."""
    reply, _ = _dispatch_command_with_markup(text, state=state, allow_free_chat=allow_free_chat)
    return reply


def process_telegram_commands(state):
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not chat_id:
        return

    telegram_state = state.setdefault("telegram", {})
    last_update_id = telegram_state.get("last_update_id")
    offset = last_update_id + 1 if last_update_id is not None else None

    for update in _get_updates(offset):
        telegram_state["last_update_id"] = update["update_id"]

        # 1) Clique em botão inline (callback_query)
        cb = update.get("callback_query")
        if isinstance(cb, dict):
            cb_msg = cb.get("message") or {}
            if str(cb_msg.get("chat", {}).get("id")) != str(chat_id):
                continue
            answer_callback_query(cb.get("id"))
            reply, markup = handle_callback_query(cb.get("data"), state=state)
            if reply:
                batches = build_message_batches([reply])
                for i, batch in enumerate(batches):
                    send_telegram_message(
                        batch,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                        reply_markup=markup if i == len(batches) - 1 else None,
                    )
            continue

        # 2) Mensagem normal ou comando
        message = update.get("message") or {}
        if str(message.get("chat", {}).get("id")) != str(chat_id):
            continue

        reply, markup = _dispatch_command_with_markup(
            (message.get("text") or "").strip(),
            state=state,
            allow_free_chat=True,
        )
        if reply is not None:
            batches = build_message_batches([reply])
            for i, batch in enumerate(batches):
                send_telegram_message(
                    batch,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=markup if i == len(batches) - 1 else None,
                )
