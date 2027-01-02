"""Envia mensagens e fotos pro Telegram via Bot API com HTML limpo e seguro.

Usa parse_mode="HTML" em vez do Markdown v1 legado (que quebrava silenciosamente
quando títulos de K-pop tinham `_`, `*` ou `[`, como `fromis_9` ou `[MV]`), e
faz fallback automático pra texto puro caso a API ainda rejeite alguma tag.
"""
import html
import os
import re
import time
from urllib.parse import quote_plus

import requests

from security import (
    fetch_bounded_bytes,
    get_http_session,
    is_safe_http_url,
    redact_secrets,
    safe_error_summary,
    sanitize_telegram_html_strict,
)

TELEGRAM_API_BASE = "https://api.telegram.org"

# limites oficiais da API do Telegram
TELEGRAM_MESSAGE_LIMIT = 4096
TELEGRAM_CAPTION_LIMIT = 1024

_TAG_RE = re.compile(r"<[^>]+>")


def esc(text):
    """Escapa texto comum pra inserção segura em HTML do Telegram."""
    return html.escape(str(text or ""), quote=False)


def html_link(label, url):
    """Monta um hyperlink HTML seguro (<a href="...">label</a>) apenas para URLs HTTP(S) válidas."""
    if not is_safe_http_url(url):
        return esc(label)
    safe_url = html.escape(str(url).strip(), quote=True)
    return f'<a href="{safe_url}">{esc(label)}</a>'


def strip_html(text):
    """Remove tags HTML simples (usado como fallback de segurança)."""
    return html.unescape(_TAG_RE.sub("", str(text or ""))).strip()


def sanitize_telegram_html(text, allowed_urls=None):
    """Aplica allowlist estrita de tags HTML do Telegram e bloqueia links fora
    de `allowed_urls` (quando informado)."""
    return sanitize_telegram_html_strict(text, allowed_urls=allowed_urls)


def build_message_batches(messages, separator="\n\n"):
    """Agrupa uma lista de mensagens em lotes respeitando o limite de 4096
    caracteres do Telegram."""
    batches = []
    current = ""
    for msg in messages:
        if not msg:
            continue
        candidate = msg if not current else current + separator + msg
        if len(candidate) > TELEGRAM_MESSAGE_LIMIT:
            if current:
                batches.append(current)
            if len(msg) <= TELEGRAM_MESSAGE_LIMIT:
                current = msg
            else:
                # quebra por linha pra não cortar tag HTML no meio
                chunks = _split_long_message(msg, TELEGRAM_MESSAGE_LIMIT)
                batches.extend(chunks[:-1])
                current = chunks[-1]
        else:
            current = candidate
    if current:
        batches.append(current)
    return batches


def _split_long_message(text, limit):
    lines = text.split("\n")
    chunks = []
    current = ""
    for line in lines:
        if len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            for i in range(0, len(line), limit):
                part = line[i : i + limit]
                if len(part) == limit:
                    chunks.append(part)
                else:
                    current = part
            continue
        candidate = line if not current else current + "\n" + line
        if len(candidate) > limit:
            if current:
                chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [text[:limit]]


def send_telegram_message(
    text,
    parse_mode="HTML",
    disable_web_page_preview=True,
    reply_markup=None,
):
    """Envia mensagem de texto. Se parse_mode="HTML" falhar com erro 400
    (tag malformada), reenvia automaticamente em texto puro pra nunca perder
    uma novidade silenciosamente."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")

    if not token or not chat_id:
        print("[telegram] TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID não configurados. Mensagem que seria enviada:")
        print(text)
        return True

    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": disable_web_page_preview,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup

    ok = False
    try:
        session = get_http_session()
        resp = session.post(url, json=payload, timeout=(5, 15))
        if resp.status_code == 200:
            ok = True
        elif resp.status_code == 400 and parse_mode:
            print(
                f"[telegram] erro 400 com parse_mode={parse_mode}, reenviando em texto puro: "
                f"{redact_secrets(resp.text)}"
            )
            fallback_payload = {
                "chat_id": chat_id,
                "text": strip_html(text) if parse_mode == "HTML" else text,
                "disable_web_page_preview": disable_web_page_preview,
            }
            if reply_markup:
                fallback_payload["reply_markup"] = reply_markup
            retry_resp = session.post(url, json=fallback_payload, timeout=(5, 15))
            if retry_resp.status_code == 200:
                ok = True
            else:
                print(
                    f"[telegram] fallback também falhou ({retry_resp.status_code}): "
                    f"{redact_secrets(retry_resp.text)}"
                )
        else:
            print(f"[telegram] erro ao enviar mensagem ({resp.status_code}): {redact_secrets(resp.text)}")
    except Exception as exc:
        print(f"[telegram] exceção ao enviar mensagem: {safe_error_summary(exc)}")

    time.sleep(0.4)
    return ok


def send_chat_action(action="typing"):
    """Envia indicador visual de 'digitando...' no Telegram (best-effort, <150ms)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return False
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendChatAction"
    try:
        resp = get_http_session().post(
            url,
            json={"chat_id": chat_id, "action": action},
            timeout=(3, 5),
        )
        return resp.status_code == 200
    except Exception:
        return False


def send_telegram_photo(photo_url, caption, parse_mode="HTML", reply_markup=None, upload_bytes_fallback=True):
    """Envia uma foto com legenda curta (ex: capa do álbum, thumbnail de MV ou
    selca do Reddit). Se o Telegram recusar a URL externa (comum em i.redd.it),
    baixa os bytes da imagem (máx 5 MB) e envia diretamente via multipart/form-data
    pra foto abrir direto no chat sem link externo!"""
    if not is_safe_http_url(photo_url) or len(caption) > TELEGRAM_CAPTION_LIMIT:
        return send_telegram_message(
            caption,
            parse_mode=parse_mode,
            disable_web_page_preview=False,
            reply_markup=reply_markup,
        )

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print(f"[telegram] Foto ({photo_url}) + legenda que seriam enviadas:")
        print(caption)
        return True

    url = f"{TELEGRAM_API_BASE}/bot{token}/sendPhoto"
    payload = {
        "chat_id": chat_id,
        "photo": photo_url,
        "caption": caption,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup

    try:
        resp = get_http_session().post(url, json=payload, timeout=(5, 15))
        if resp.status_code == 200:
            time.sleep(0.4)
            return True
        print(f"[telegram] sendPhoto por URL falhou ({resp.status_code}): {redact_secrets(resp.text)}")
    except Exception as exc:
        print(f"[telegram] exceção em sendPhoto por URL: {safe_error_summary(exc)}")

    # fallback: baixa a imagem e faz upload direto dos bytes pro Telegram (funciona mesmo pra i.redd.it!)
    if upload_bytes_fallback:
        try:
            img_bytes = fetch_bounded_bytes(
                photo_url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; SoraKpopBot/3.0)"},
                timeout=(5, 12),
                max_bytes=5 * 1024 * 1024,
            )
            if img_bytes:
                form_data = {"chat_id": chat_id, "caption": caption}
                if parse_mode:
                    form_data["parse_mode"] = parse_mode
                if reply_markup:
                    import json as _json

                    form_data["reply_markup"] = _json.dumps(reply_markup)
                up_resp = get_http_session().post(
                    url,
                    data=form_data,
                    files={"photo": ("image.jpg", img_bytes, "image/jpeg")},
                    timeout=(5, 20),
                )
                if up_resp.status_code == 200:
                    time.sleep(0.4)
                    return True
                print(f"[telegram] sendPhoto upload falhou ({up_resp.status_code}): {redact_secrets(up_resp.text)}")
        except Exception as exc:
            print(f"[telegram] exceção em sendPhoto upload: {safe_error_summary(exc)}")

    return send_telegram_message(
        caption,
        parse_mode=parse_mode,
        disable_web_page_preview=False,
        reply_markup=reply_markup,
    )


def format_instant_alert(item):
    """Formata um plantão imediato (MV oficial ou álbum/single novo) com
    visual limpo, legenda amigável e botões inline de acesso rápido."""
    group = esc(item.group) if item.group else "Lançamento"
    title = esc(item.title)
    summary = esc(item.summary) if item.summary and item.summary != item.title else ""

    if item.kind == "mv":
        header = f"🎬 <b>MV novo • {group}</b>"
        body = f"Saiu o clipe de <b>{title}</b>!"
        if summary:
            body += f"\n{summary}"
    else:
        header = f"💿 <b>Lançamento • {group}</b>"
        body = f"Acabou de sair <b>{title}</b>!"
        if summary:
            body += f"\n{summary}"

    buttons = []
    if item.kind == "mv" and is_safe_http_url(item.url):
        buttons.append({"text": "▶️ Assistir no YouTube", "url": item.url})
    else:
        spotify_url = item.extra_links.get("spotify")
        ytm_url = item.extra_links.get("youtube_music")
        apple_url = item.extra_links.get("apple_music") or item.url
        if not spotify_url and (item.group or item.title):
            q = quote_plus(f"{item.group} {item.title}".strip())
            spotify_url = f"https://open.spotify.com/search/{q}"
        if not ytm_url and (item.group or item.title):
            q = quote_plus(f"{item.group} {item.title}".strip())
            ytm_url = f"https://music.youtube.com/search?q={q}"
        if is_safe_http_url(spotify_url):
            buttons.append({"text": "🎧 Spotify", "url": spotify_url})
        if is_safe_http_url(ytm_url):
            buttons.append({"text": "▶️ YT Music", "url": ytm_url})
        if is_safe_http_url(apple_url):
            buttons.append({"text": "🍎 Apple Music", "url": apple_url})

    if item.extra_sources_count > 0:
        body += f"\n<i>(+{item.extra_sources_count} fonte{'s' if item.extra_sources_count > 1 else ''})</i>"

    caption = f"{header}\n\n{body}"
    if not buttons and is_safe_http_url(item.url):
        caption += f"\n\n{html_link('Abrir link', item.url)}"

    safe_photo = item.image_url if is_safe_http_url(item.image_url) else None
    reply_markup = {"inline_keyboard": [buttons]} if buttons else None
    return caption, safe_photo, reply_markup


def _format_duration(seconds):
    if not seconds or seconds <= 0:
        return ""
    mins, secs = divmod(int(seconds), 60)
    if mins >= 60:
        hrs, mins = divmod(mins, 60)
        return f"{hrs}h{mins:02d}"
    if mins > 0:
        return f"{mins} min"
    return f"{secs}s"


def _render_item_line(item):
    group_prefix = f"<b>{esc(item.group)}</b> — " if item.group else ""
    text = esc(item.summary or item.title)
    dur = _format_duration(item.duration_seconds) if item.kind in ("video", "mv", "teaser") else ""
    dur_part = f" ({dur})" if dur else ""
    src_label = item.source_name or {
        "youtube": "YouTube",
        "itunes": "Apple Music",
        "google_news": "Notícia",
        "melon": "Melon",
        "reddit": "r/kpop",
        "kpop_rss": "Matéria",
    }.get(item.source, "Link")

    extra = ""
    if item.extra_sources_count > 0:
        extra = f" · +{item.extra_sources_count}"

    if item.url:
        return f"• {group_prefix}{text}{dur_part} ({html_link(src_label, item.url)}{extra})"
    return f"• {group_prefix}{text}{dur_part}"


def answer_callback_query(callback_query_id, text=None):
    """Confirma o clique em botão inline pro Telegram (remove o ícone de loading)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token or not callback_query_id:
        return True
    url = f"{TELEGRAM_API_BASE}/bot{token}/answerCallbackQuery"
    payload = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text[:180]
    try:
        resp = get_http_session().post(url, json=payload, timeout=(5, 10))
        return resp.status_code == 200
    except Exception as exc:
        print(f"[telegram] erro em answerCallbackQuery: {safe_error_summary(exc)}")
        return False


def edition_action_keyboard():
    """Botões interativos exibidos abaixo das Edições Diárias."""
    return {
        "inline_keyboard": [
            [
                {"text": "🎧 Playlist pro meu mood", "callback_data": "action:mood"},
                {"text": "🎙️ Coluna da Sora", "callback_data": "action:coluna"},
            ],
            [
                {"text": "✨ Curiosidade GG", "callback_data": "action:curiosidade"},
                {"text": "🔥 Em alta agora", "callback_data": "action:buzz"},
            ],
        ]
    }


def editorial_action_keyboard():
    """Botões interativos abaixo de colunas/curiosidades/playlists/raio-x."""
    return {
        "inline_keyboard": [
            [
                {"text": "❤️ Amei", "callback_data": "feedback:like"},
                {"text": "👎 Não é minha vibe", "callback_data": "feedback:dislike"},
            ],
            [
                {"text": "💿 Raio-X de álbum", "callback_data": "action:album"},
                {"text": "🎧 Montar playlist", "callback_data": "action:mood"},
            ],
            [
                {"text": "🎙️ Outra coluna", "callback_data": "action:coluna"},
                {"text": "📸 Selcas novas", "callback_data": "action:selcas"},
            ],
        ]
    }


def shelf_keyboard(shelf_entries):
    """Botões pra retomar qualquer álbum da Estante exatamente de onde parou."""
    rows = []
    for idx, entry in enumerate((shelf_entries or [])[:6]):
        alb = str(entry.get("album") or "")[:30]
        trk = int(entry.get("last_track") or 1)
        rows.append([{"text": f"▶️ {alb} (Faixa {trk + 1})", "callback_data": f"shelf:resume:{idx}"}])
    rows.append([{"text": "💿 Explorar álbum novo", "callback_data": "action:album"}])
    return {"inline_keyboard": rows}


def album_session_keyboard():
    """Botões de navegação faixa-a-faixa durante o Raio-X de Álbum (/album)."""
    return {
        "inline_keyboard": [
            [
                {"text": "⏭️ Próxima faixa", "callback_data": "album:next"},
                {"text": "🎹 Mais do instrumental", "callback_data": "album:instrumental"},
            ],
            [
                {"text": "📖 Mais da letra", "callback_data": "album:lyrics"},
                {"text": "💃 Coreografia & Conceito", "callback_data": "album:choreo"},
            ],
            [
                {"text": "💿 Trocar de álbum", "callback_data": "album:change"},
            ],
        ]
    }


def mood_selector_keyboard():
    """Botões clicáveis de humor/mood para a seleção musical da semana."""
    return {
        "inline_keyboard": [
            [
                {"text": "⚡ Energia / Treino", "callback_data": "mood:energia"},
                {"text": "☁️ Calma / Aconchego", "callback_data": "mood:calma"},
            ],
            [
                {"text": "💔 Melancólica / Chuva", "callback_data": "mood:melancolica"},
                {"text": "🔥 Girl Crush", "callback_data": "mood:girlcrush"},
            ],
            [
                {"text": "🌙 Madrugada / Synth", "callback_data": "mood:madrugada"},
                {"text": "🖤 Sombria / Conceitual", "callback_data": "mood:sombria"},
            ],
            [
                {"text": "🎀 Verão / Pop leve", "callback_data": "mood:verao"},
                {"text": "✨ Nostálgica (2ª/3ª)", "callback_data": "mood:nostalgica"},
            ],
            [
                {"text": "💎 Só B-sides joias", "callback_data": "mood:bsides"},
                {"text": "☕ Estudo / Trabalho", "callback_data": "mood:estudo"},
            ],
            [
                {"text": "🎨 Descrever minha vibe personalizada...", "callback_data": "mood:custom"},
            ],
        ]
    }


def format_edition_fallback(items, period="noite", date_label="", max_items=6):
    """Renderiza uma Edição Diária enxuta em HTML mesmo sem IA (nunca despeja
    blocão gigante — limita a `max_items` destaques)."""
    selected = list(items)[:max_items]
    if period == "almoco":
        greeting = f"☀️ <b>Sora • Edição do Almoço</b>{f' ({esc(date_label)})' if date_label else ''}"
    else:
        greeting = f"🌙 <b>Sora • Edição da Noite</b>{f' ({esc(date_label)})' if date_label else ''}"

    favorites = [it for it in selected if it.is_favorite]
    radar = [it for it in selected if not it.is_favorite]

    sections = [greeting]

    def _build_section(section_items):
        lines = []
        shorts_by_group = {}
        regular = []
        for it in section_items:
            if it.kind == "short":
                shorts_by_group.setdefault(it.group or "Shorts", []).append(it)
            else:
                regular.append(it)

        for it in regular:
            lines.append(_render_item_line(it))

        for grp, shorts in shorts_by_group.items():
            if len(shorts) == 1:
                s = shorts[0]
                lines.append(f"• 📱 <b>{esc(grp)}</b> — {esc(s.title)} ({html_link('Short', s.url)})")
            else:
                links = " · ".join(html_link(str(i + 1), s.url) for i, s in enumerate(shorts[:6]) if s.url)
                lines.append(f"• 📱 <b>{esc(grp)}</b> — {len(shorts)} Shorts novos ({links})")
        return "\n".join(lines)

    if favorites:
        sections.append("💖 <b>Seus grupos</b>\n" + _build_section(favorites))
    if radar:
        sections.append("✨ <b>Giro pelos Girl Groups</b>\n" + _build_section(radar))

    return "\n\n".join(sections)
