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

from ai import compose_daily_edition
from config import build_muted_set, is_group_muted, load_all_config
from models import UpdateItem, normalize_group_name
from security import safe_error_summary
from sources.google_news import check_google_news
from sources.itunes import check_itunes
from sources.kpop_radar import check_kpop_radar
from sources.melon import check_melon
from sources.youtube import check_youtube
from state import load_state, save_state
from telegram_commands import process_telegram_commands
from telegram_notify import (
    build_message_batches,
    format_edition_fallback,
    format_instant_alert,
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
        if now.hour >= evening_h:
            slot_name = "noite"
        elif now.hour >= lunch_h:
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

    # favoritos primeiro; dentro de cada grupo, MVs/comebacks/debuts antes de Shorts
    kind_order = {
        "mv": 0,
        "release": 1,
        "comeback": 2,
        "debut": 3,
        "teaser": 4,
        "chart": 5,
        "news": 6,
        "video": 7,
        "short": 8,
    }
    items.sort(key=lambda it: (0 if it.is_favorite else 1, kind_order.get(it.kind, 9), -it.published_ts))

    edition_html = compose_daily_edition(items, period=period, date_label=date_label)
    if not edition_html:
        edition_html = format_edition_fallback(items, period=period, date_label=date_label)

    batches = build_message_batches([edition_html])
    all_ok = True
    for batch in batches:
        if not send_telegram_message(batch, parse_mode="HTML", disable_web_page_preview=True):
            all_ok = False

    if all_ok:
        _log_activity_items(state, items)
        _increment_weekly_counts(state, items)
        state["pending_edition"] = []
        if slot_key:
            state["last_edition_slot"] = slot_key

    return all_ok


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
    slot = _determine_edition_slot(settings, state, now_dt=now_dt)

    edition_sent = False
    if slot:
        slot_key, period_name, date_label = slot
        edition_sent = send_pending_edition(
            state,
            period=period_name,
            date_label=date_label,
            slot_key=slot_key,
            muted_groups=muted_set,
        )
    elif force_edition and state.get("pending_edition"):
        now_local = now_dt if now_dt is not None else _get_local_now(settings.get("timezone", "America/Sao_Paulo"))
        period_name = "almoco" if now_local.hour < 17 else "noite"
        edition_sent = send_pending_edition(
            state,
            period=period_name,
            date_label=now_local.strftime("%d/%m"),
            muted_groups=muted_set,
        )

    elapsed = time.perf_counter() - t_start
    print(
        f"{len(urgent_items)} plantão(ões), {len(regular_items)} item(ns) enfileirado(s) "
        f"(fila atual: {len(state.get('pending_edition', []))}), "
        f"edição enviada: {edition_sent}, {len(alerts)} alerta(s), duração: {elapsed:.2f}s."
    )

    for batch in build_message_batches(alerts):
        send_telegram_message(batch, parse_mode=None)

    _prune_activity_log(state)
    _prune_ai_cache(state)
    _prune_http_cache(state)
    save_state(state)


if __name__ == "__main__":
    main()
