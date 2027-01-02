"""Orquestrador principal da Sora (Arquitetura em 2 Camadas):

1. Camada 1 — Radar Geral de Girl Groups (`check_kpop_radar`):
   Cobre todos os girl groups ativos (+ solistas femininas) e novos debuts
   automaticamente, cortando 100% de boy groups e respeitando `/mute`.
2. Camada 2 — Grupos Favoritos (`config/groups.yaml` + `/fav`):
   Monitora de perto YouTube (MVs, teasers, variety, Shorts), iTunes/Apple Music,
   Google News e Melon Top 100.

Ritmo de entrega (anti-redes sociais):
- MV oficial novo ou álbum/single novo (`urgent=True`) -> Plantão imediato com capa/botões!
- Todo o resto -> Acumula na fila `state["pending_edition"]` e sai em 2 edições
  diárias bonitas e fáceis de ler: Almoço (12h BRT) e Noite (20h BRT).

Uso:
    python src/main.py
    FORCE_SEND_EDITION=1 python src/main.py   # envia a edição pendente na hora
"""
from datetime import datetime, timedelta, timezone
import difflib
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ai import (
    compose_daily_edition,
    generate_idol_curiosity,
    generate_kpop_column,
    generate_spotlight_track_pill,
    is_enabled as ai_is_enabled,
)
from comeback_calendar import extract_and_update_calendar, get_eve_reminders
from config import build_muted_set, is_group_muted, load_all_config
from gg_filter import should_reject_item
from models import UpdateItem, normalize_group_name
from security import safe_error_summary
from sources.google_news import check_google_news
from sources.itunes import check_itunes
from sources.kpop_radar import check_kpop_radar
from sources.melon import check_melon
from sources.sns_selcas import fetch_fresh_selcas
from sources.youtube import check_youtube
from sources.youtube_stages import check_youtube_stages
from state import load_state, save_state
from telegram_commands import process_telegram_commands
from telegram_notify import (
    build_message_batches,
    edition_action_keyboard,
    editorial_action_keyboard,
    format_edition_fallback,
    format_instant_alert,
    mood_selector_keyboard,
    send_telegram_message,
    send_telegram_photo,
)

SOURCE_CHECKS = [check_youtube, check_itunes, check_google_news, check_melon]

FAILURE_ALERT_THRESHOLD = 3
ACTIVITY_LOG_MAX_AGE_DAYS = 14
ACTIVITY_LOG_MAX_ENTRIES = 500
AI_CACHE_MAX_AGE_DAYS = 3
AI_CACHE_MAX_ENTRIES = 300
PENDING_EDITION_MAX_AGE_HOURS = 48
PENDING_EDITION_MAX_ITEMS = 60
HTTP_CACHE_MAX_AGE_DAYS = 14
HTTP_CACHE_MAX_ENTRIES = 200

# prioridade pra escolher o melhor representante na fusão cross-source
_SOURCE_PRIORITY = {
    "youtube": 5,
    "itunes": 5,
    "kpop_rss": 4,
    "reddit": 3,
    "melon": 3,
    "google_news": 2,
}


def _get_local_now(tz_name="America/Sao_Paulo"):
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(tz_name))
    except Exception:
        return datetime.now(timezone(timedelta(hours=-3)))


def _log_activity_items(state, items):
    if not items:
        return
    log = state.setdefault("activity_log", [])
    now = time.time()
    for item in items:
        log.append(
            {
                "ts": now,
                "group": item.group,
                "kind": item.kind,
                "source": item.source,
                "brief": item.brief_text(),
                "url": item.url,
                "text": item.brief_text(),  # compatibilidade com código/state antigo
            }
        )


def _increment_weekly_counts(state, items):
    if not items:
        return
    weekly_root = state.setdefault("weekly_counts", {})
    source_key_map = {
        "youtube": "check_youtube",
        "itunes": "check_itunes",
        "google_news": "check_google_news",
        "melon": "check_melon",
        "kpop_rss": "radar_kpop",
        "reddit": "radar_kpop",
    }
    for item in items:
        grp = item.group or "Girl Groups"
        src_key = source_key_map.get(item.source, item.source)
        bucket = weekly_root.setdefault(grp, {})
        bucket[src_key] = bucket.get(src_key, 0) + 1


def _prune_activity_log(state):
    log = state.get("activity_log")
    if not log:
        return
    cutoff = time.time() - ACTIVITY_LOG_MAX_AGE_DAYS * 86400
    log = [entry for entry in log if entry.get("ts", 0) >= cutoff]
    state["activity_log"] = log[-ACTIVITY_LOG_MAX_ENTRIES:]


def _prune_ai_cache(state):
    cache = state.get("ai_cache")
    if not cache:
        return
    cutoff = time.time() - AI_CACHE_MAX_AGE_DAYS * 86400
    fresh = {k: v for k, v in cache.items() if v.get("ts", 0) >= cutoff}
    if len(fresh) > AI_CACHE_MAX_ENTRIES:
        newest_first = sorted(fresh.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True)
        fresh = dict(newest_first[:AI_CACHE_MAX_ENTRIES])
    state["ai_cache"] = fresh


def _prune_pending_edition(state):
    pending = state.get("pending_edition")
    if not pending:
        return
    cutoff = time.time() - PENDING_EDITION_MAX_AGE_HOURS * 3600
    fresh = [d for d in pending if float(d.get("published_ts") or time.time()) >= cutoff]
    state["pending_edition"] = fresh[-PENDING_EDITION_MAX_ITEMS:]


def _prune_http_cache(state):
    cache = state.get("http_cache")
    if not cache:
        return
    cutoff = time.time() - HTTP_CACHE_MAX_AGE_DAYS * 86400
    fresh = {k: v for k, v in cache.items() if isinstance(v, dict) and v.get("ts", 0) >= cutoff}
    if len(fresh) > HTTP_CACHE_MAX_ENTRIES:
        newest = sorted(fresh.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True)
        fresh = dict(newest[:HTTP_CACHE_MAX_ENTRIES])
    state["http_cache"] = fresh


def _dedup_items(items, muted_groups=None):
    """Remove itens de grupos silenciados (lookup O(1)) e funde duplicatas entre
    fontes diferentes usando índices por ID, URL e grupo normalizado."""
    muted_set = (
        muted_groups
        if isinstance(muted_groups, (set, frozenset))
        else build_muted_set(muted_groups)
    )
    kept = []
    by_id = {}
    by_url = {}
    by_group = {}

    for item in items:
        if item.group and is_group_muted(item.group, muted_set):
            continue
        # rede de segurança final: nunca deixa boy group ou fofoca tosca entrar na fila/edição
        if should_reject_item(item.group, item.title, item.summary, allow_if_favorite=item.is_favorite):
            continue

        norm_g = normalize_group_name(item.group)
        merged_idx = None

        if item.id in by_id:
            merged_idx = by_id[item.id]
        elif item.url and item.url in by_url:
            merged_idx = by_url[item.url]
        elif norm_g and norm_g in by_group:
            item_text = (item.summary or item.title).lower()
            for idx in by_group[norm_g]:
                existing = kept[idx]
                if item.kind == existing.kind and item.kind in ("mv", "release"):
                    merged_idx = idx
                    break
                sim = difflib.SequenceMatcher(
                    None,
                    item_text,
                    (existing.summary or existing.title).lower(),
                ).ratio()
                if sim >= 0.72:
                    merged_idx = idx
                    break

        if merged_idx is not None:
            existing = kept[merged_idx]
            if _SOURCE_PRIORITY.get(item.source, 0) > _SOURCE_PRIORITY.get(existing.source, 0):
                item.extra_sources_count += existing.extra_sources_count + 1
                item.is_favorite = item.is_favorite or existing.is_favorite
                if not item.image_url and existing.image_url:
                    item.image_url = existing.image_url
                kept[merged_idx] = item
                by_id[item.id] = merged_idx
                if item.url:
                    by_url[item.url] = merged_idx
            else:
                existing.extra_sources_count += 1
                existing.is_favorite = existing.is_favorite or item.is_favorite
                if not existing.image_url and item.image_url:
                    existing.image_url = item.image_url
        else:
            new_idx = len(kept)
            kept.append(item)
            by_id[item.id] = new_idx
            if item.url:
                by_url[item.url] = new_idx
            if norm_g:
                by_group.setdefault(norm_g, []).append(new_idx)

    return kept


def _determine_edition_slot(settings, state, now_dt=None):
    """Verifica se já chegou a hora de enviar a Edição do Almoço ou da Noite.

    Retorna `(slot_key, period_name, date_label)` se for hora de enviar, ou None.
    Ex: `("2026-12-11:almoco", "almoco", "11/12")`.
    """
    tz_name = settings.get("timezone", "America/Sao_Paulo")
    now = now_dt if now_dt is not None else _get_local_now(tz_name)
    today_iso = now.strftime("%Y-%m-%d")
    date_label = now.strftime("%d/%m")

    hours = sorted(int(h) for h in (settings.get("edition_hours") or [12, 20]))
    if not hours:
        return None

    slot_name = None
    if len(hours) == 1:
        if now.hour >= hours[0]:
            slot_name = "noite" if hours[0] >= 17 else "almoco"
    else:
        lunch_h, evening_h = hours[0], hours[-1]
        # janela real do almoço: até 3h depois de lunch_h (ex: 12h–14h59);
        # evita mandar "Edição do Almoço" às 16h! O que chegar à tarde acumula pra noite (20h).
        lunch_cutoff = min(lunch_h + 3, evening_h)
        if now.hour >= evening_h:
            slot_name = "noite"
        elif lunch_h <= now.hour < lunch_cutoff:
            slot_name = "almoco"

    if not slot_name:
        return None

    slot_key = f"{today_iso}:{slot_name}"
    if state.get("last_edition_slot") == slot_key:
        return None

    return slot_key, slot_name, date_label


def send_pending_edition(state, period="noite", date_label="", slot_key=None, muted_groups=None):
    """Compõe e envia a Edição Diária com os itens acumulados em
    `state["pending_edition"]`. Retorna True se enviou, False se estava vazia
    ou falhou."""
    raw_pending = state.get("pending_edition") or []
    if not raw_pending:
        return False

    items = [UpdateItem.from_dict(d) for d in raw_pending]
    items = _dedup_items(items, muted_groups=muted_groups)
    if not items:
        state["pending_edition"] = []
        return False

    # favoritos primeiro; dentro de cada grupo, MVs/comebacks/debuts/buzz antes de Shorts
    kind_order = {
        "mv": 0,
        "release": 1,
        "comeback": 2,
        "debut": 3,
        "stage": 4,
        "buzz": 5,
        "teaser": 6,
        "chart": 7,
        "news": 8,
        "video": 9,
        "short": 10,
    }
    items.sort(key=lambda it: (0 if it.is_favorite else 1, kind_order.get(it.kind, 10), -it.published_ts))

    max_items = 8 if period == "almoco" else 7
    selected_items = items[:max_items]

    edition_html = compose_daily_edition(selected_items, period=period, date_label=date_label, max_items=max_items)
    if not edition_html:
        edition_html = format_edition_fallback(selected_items, period=period, date_label=date_label, max_items=max_items)

    markup = edition_action_keyboard()
    batches = build_message_batches([edition_html])
    all_ok = True
    for idx, batch in enumerate(batches):
        if not send_telegram_message(
            batch,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=markup if idx == len(batches) - 1 else None,
        ):
            all_ok = False

    if all_ok:
        _log_activity_items(state, selected_items)
        _increment_weekly_counts(state, selected_items)
        state["pending_edition"] = []
        if slot_key:
            state["last_edition_slot"] = slot_key

    return all_ok


def _maybe_send_evening_editorial(state, settings, groups, muted_groups, now_local):
    """Na Edição da Noite (1x por dia), envia uma pílula editorial gostosa de
    ler — alternando entre 3 formatos:
    - mini-coluna estilo @kpoppersensato (dia % 3 == 0);
    - curiosidade real de integrantes/bastidores (dia % 3 == 1);
    - Raio-X de uma faixa/b-side icônica: produção, instrumental e letra (dia % 3 == 2)."""
    if not settings.get("evening_editorial_enabled", True) or not ai_is_enabled():
        return False

    today_iso = now_local.strftime("%Y-%m-%d")
    if state.get("last_editorial_date") == today_iso:
        return False

    fav_names = [g.get("name") for g in (groups or []) if g.get("name") and not g.get("paused")]
    recent_topics = state.get("recent_editorial_topics") or []

    slot_mod = now_local.day % 3
    if slot_mod == 0:
        text = generate_kpop_column(
            favorite_groups=fav_names,
            muted_groups=muted_groups,
            recent_topics=recent_topics,
        )
    elif slot_mod == 1:
        text = generate_idol_curiosity(
            favorite_groups=fav_names,
            muted_groups=muted_groups,
            recent_topics=recent_topics,
        )
    else:
        text = generate_spotlight_track_pill(
            favorite_groups=fav_names,
            muted_groups=muted_groups,
            recent_topics=recent_topics,
        )

    if not text:
        return False

    sent = send_telegram_message(
        text,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=editorial_action_keyboard(),
    )
    if sent:
        state["last_editorial_date"] = today_iso
        first_line = text.split("\n", 1)[0].strip()[:120]
        if first_line:
            topics = state.setdefault("recent_editorial_topics", [])
            topics.append(first_line)
            state["recent_editorial_topics"] = topics[-16:]
    return sent


def _maybe_send_weekly_mood_checkin(state, settings, now_local):
    """1x por semana (padrão: sexta-feira a partir das 17h BRT), pergunta o
    mood da usuária com botões clicáveis pra montar a seleção musical da semana."""
    if not settings.get("weekly_mood_checkin_enabled", True):
        return False

    target_weekday = int(settings.get("mood_checkin_weekday", 4))  # 0=seg ... 4=sex
    target_hour = int(settings.get("mood_checkin_hour", 17))
    if now_local.weekday() != target_weekday or now_local.hour < target_hour:
        return False

    iso_year, iso_week, _ = now_local.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"
    if state.get("last_mood_checkin_week") == week_key:
        return False

    msg = (
        "🎧 <b>Ei! Chegou a hora da sua seleção musical da semana</b> 🌸\n\n"
        "Como tá o seu humor hoje? Escolhe um mood aqui embaixo que eu separo "
        "faixas incríveis de <b>girl groups</b> pra você — ou clica em "
        "<i>Descrever minha vibe</i> pra me contar exatamente o estilo de playlist que você quer!"
    )
    sent = send_telegram_message(
        msg,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=mood_selector_keyboard(),
    )
    if sent:
        state["last_mood_checkin_week"] = week_key
    return sent


def _record_source_result(health, alerts, health_key, friendly_label, exc=None):
    entry = health.setdefault(health_key, {"fail_count": 0, "alerted": False})
    if exc is None:
        entry["fail_count"] = 0
        entry["alerted"] = False
        return
    entry["fail_count"] += 1
    if entry["fail_count"] >= FAILURE_ALERT_THRESHOLD and not entry["alerted"]:
        alerts.append(
            f'Fonte "{friendly_label}" falhando há '
            f'{entry["fail_count"]} execuções seguidas: {safe_error_summary(exc)}'
        )
        entry["alerted"] = True


def main(now_dt=None):
    t_start = time.perf_counter()
    state = load_state()

    # quando o webhook (Cloudflare Worker) está ativo, pula o polling getUpdates pra evitar 409 toda hora
    use_webhook = os.environ.get("USE_TELEGRAM_WEBHOOK", "").strip().lower() in ("1", "true", "yes")
    if not use_webhook:
        process_telegram_commands(state)

    groups, muted_groups, settings = load_all_config()
    muted_set = build_muted_set(muted_groups)

    collected = []
    alerts = []
    health = state.setdefault("source_health", {})

    # 1) Camada 1: Radar Geral de Girl Groups (funciona mesmo com groups: [])
    if settings.get("radar_enabled", True):
        try:
            radar_items = check_kpop_radar(
                state,
                favorite_groups=groups,
                muted_groups=muted_groups,
                settings=settings,
            )
            collected.extend(radar_items)
            _record_source_result(health, alerts, "kpop_radar:global", "Radar de Girl Groups", None)
        except Exception as exc:
            print(f"[main] erro no Radar de Girl Groups: {safe_error_summary(exc)}")
            _record_source_result(health, alerts, "kpop_radar:global", "Radar de Girl Groups", exc)

    # 1b) Camada 1b: Stages & Performances no YouTube (KBS, SBS, MBC, Mnet, Studio Choom, it's Live)
    if settings.get("radar_enabled", True):
        try:
            stage_items = check_youtube_stages(
                state,
                favorite_groups=groups,
                muted_groups=muted_groups,
            )
            collected.extend(stage_items)
            _record_source_result(health, alerts, "youtube_stages:global", "Stages no YouTube", None)
        except Exception as exc:
            print(f"[main] erro em Stages no YouTube: {safe_error_summary(exc)}")
            _record_source_result(health, alerts, "youtube_stages:global", "Stages no YouTube", exc)

    # 2) Camada 2: Grupos Favoritos configurados (YouTube, iTunes, Google News, Melon)
    for group in groups:
        name = group.get("name", "Grupo sem nome")
        if group.get("paused") or is_group_muted(name, muted_set):
            continue
        for check_fn in SOURCE_CHECKS:
            health_key = f"{check_fn.__name__}:{name}"
            fonte = check_fn.__name__.replace("check_", "").replace("_", " ")
            try:
                items = check_fn(group, state)
                collected.extend(items)
                _record_source_result(health, alerts, health_key, f'{fonte} ({name})', None)
            except Exception as exc:
                print(f"[main] erro checando {check_fn.__name__} pra '{name}': {safe_error_summary(exc)}")
                _record_source_result(health, alerts, health_key, f'{fonte} ({name})', exc)

    collected = _dedup_items(collected, muted_groups=muted_set)

    now_local = now_dt if now_dt is not None else _get_local_now(settings.get("timezone", "America/Sao_Paulo"))
    # alimenta automaticamente a agenda de comebacks/debuts futuros com datas extraídas das novidades
    if settings.get("calendar_reminders_enabled", True) and collected:
        try:
            extract_and_update_calendar(collected, state, muted_groups=muted_groups, now_local=now_local)
        except Exception as exc:
            print(f"[main] aviso ao atualizar agenda de comebacks: {safe_error_summary(exc)}")

    instant_enabled = bool(settings.get("instant_mv_and_releases", True))
    urgent_items = [it for it in collected if instant_enabled and it.urgent]
    regular_items = [it for it in collected if not (instant_enabled and it.urgent)]

    # 3) Plantões imediatos (MV oficial novo / álbum ou single lançado)
    for item in urgent_items:
        caption, photo_url, reply_markup = format_instant_alert(item)
        if photo_url:
            sent = send_telegram_photo(photo_url, caption, parse_mode="HTML", reply_markup=reply_markup)
        else:
            sent = send_telegram_message(
                caption,
                parse_mode="HTML",
                disable_web_page_preview=False,
                reply_markup=reply_markup,
            )
        if sent:
            _log_activity_items(state, [item])
            _increment_weekly_counts(state, [item])

    # 4) Enfileira itens regulares na Edição Diária (sem duplicar o que já está na fila)
    pending_raw = state.setdefault("pending_edition", [])
    existing_pending = [UpdateItem.from_dict(d) for d in pending_raw]
    combined_pending = _dedup_items(existing_pending + regular_items, muted_groups=muted_set)
    state["pending_edition"] = [it.to_dict() for it in combined_pending]
    _prune_pending_edition(state)

    # 5) Verifica se chegou a hora da Edição do Almoço ou da Noite (ou envio forçado)
    force_edition = os.environ.get("FORCE_SEND_EDITION", "").strip().lower() in ("1", "true", "yes")
    slot = _determine_edition_slot(settings, state, now_dt=now_local)

    edition_sent = False
    editorial_sent = False
    selcas_sent = 0
    if slot:
        slot_key, period_name, date_label = slot
        edition_sent = send_pending_edition(
            state,
            period=period_name,
            date_label=date_label,
            slot_key=slot_key,
            muted_groups=muted_set,
        )
        if period_name == "noite":
            editorial_sent = _maybe_send_evening_editorial(state, settings, groups, muted_groups, now_local)
            # lembrete na véspera de comebacks/debuts agendados pra amanhã
            if settings.get("calendar_reminders_enabled", True):
                reminder_html = get_eve_reminders(state, muted_groups=muted_groups, now_local=now_local)
                if reminder_html:
                    send_telegram_message(reminder_html, parse_mode="HTML", disable_web_page_preview=True)
            # até 2 selcas novas / traduções de Bubble com foto direta no Telegram!
            if settings.get("selcas_enabled", True):
                try:
                    selcas = fetch_fresh_selcas(
                        state=state,
                        favorite_groups=groups,
                        muted_groups=muted_groups,
                        max_items=2,
                        mark_seen=True,
                        today_date=now_local.date(),
                    )
                    for sc in selcas:
                        if sc.get("image_url"):
                            if send_telegram_photo(sc["image_url"], sc["caption"], parse_mode="HTML"):
                                selcas_sent += 1
                        else:
                            if send_telegram_message(sc["caption"], parse_mode="HTML", disable_web_page_preview=True):
                                selcas_sent += 1
                except Exception as exc:
                    print(f"[main] aviso ao buscar selcas/Bubble: {safe_error_summary(exc)}")
            if not edition_sent and (editorial_sent or selcas_sent > 0):
                state["last_edition_slot"] = slot_key
    elif force_edition and state.get("pending_edition"):
        period_name = "almoco" if now_local.hour < 17 else "noite"
        edition_sent = send_pending_edition(
            state,
            period=period_name,
            date_label=now_local.strftime("%d/%m"),
            muted_groups=muted_set,
        )

    # 6) Check-in semanal de mood pra seleção musical (padrão: sexta às 17h BRT)
    mood_sent = _maybe_send_weekly_mood_checkin(state, settings, now_local)

    elapsed = time.perf_counter() - t_start
    print(
        f"{len(urgent_items)} plantão(ões), {len(regular_items)} item(ns) enfileirado(s) "
        f"(fila atual: {len(state.get('pending_edition', []))}), "
        f"edição: {edition_sent}, pílula: {editorial_sent}, mood: {mood_sent}, "
        f"{len(alerts)} alerta(s), duração: {elapsed:.2f}s."
    )

    for batch in build_message_batches(alerts):
        send_telegram_message(batch, parse_mode=None)

    _prune_activity_log(state)
    _prune_ai_cache(state)
    _prune_http_cache(state)
    save_state(state)


if __name__ == "__main__":
    main()
