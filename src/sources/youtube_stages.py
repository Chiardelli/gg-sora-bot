"""Monitora performances e stages de GIRL GROUPS e SOLISTAS FEMININAS nos
principais canais de music shows e festivais do YouTube via RSS público oficial
(`https://www.youtube.com/feeds/videos.xml?channel_id=...`) — 100% gratuito,
sem gastar cota da YouTube Data API e sem bloqueio em nuvem.

Canais monitorados:
- KBS Kpop (Music Bank, KBS Song Festival, K-Choreo)
- SBS KPOP (Inkigayo, SBS Gayo Daejeon)
- MBCkpop (Show! Music Core, MBC Gayo Daejejeon)
- Mnet K-POP (M Countdown, MAMA)
- STUDIO CHOOM (BE ORIGINAL, MIX & MAX)
- it's Live (banda ao vivo)
"""
import calendar
from concurrent.futures import ThreadPoolExecutor
import re
import time

import feedparser

from config import build_muted_set, is_group_muted
from gg_filter import KNOWN_GIRL_GROUPS, is_boy_group_name, should_reject_item
from models import UpdateItem, normalize_group_name, stable_item_id
from security import fetch_bounded_bytes, is_safe_http_url, safe_error_summary

STAGE_CHANNELS = [
    {"name": "KBS Kpop", "channel_id": "UCeLPm9yH_a_QH8n6445G-Ow"},
    {"name": "SBS KPOP", "channel_id": "UCS_hnpJLQTvBkqALgapi_4g"},
    {"name": "MBCkpop", "channel_id": "UCe52oeb7Xv_KaJsEzcKXJJg"},
    {"name": "Mnet K-POP", "channel_id": "UCbD8EppRX3ZwJSou-TVo90A"},
    {"name": "STUDIO CHOOM", "channel_id": "UCEIi7zFR_wE23jFncVtd6-A"},
    {"name": "it's Live", "channel_id": "UCBkyj16n2snkRg1BAzpovXQ"},
]

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; SoraKpopBot/3.0)"}
TIMEOUT = (5, 10)
SEEN_MAX_AGE_DAYS = 14

_SKIP_STAGE_RE = re.compile(
    r"\b(?:teaser|preview|trailer|interview|behind|reaction|unboxing|highlight\s+reel|full\s+cam\s+vertical)\b",
    re.IGNORECASE,
)

# Pré-compila padrões de nomes de girl groups conhecidos (mais longos primeiro)
_SORTED_KNOWN_GGS = sorted(KNOWN_GIRL_GROUPS, key=len, reverse=True)
_KNOWN_GG_PATTERNS = [
    (name, re.compile(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", re.IGNORECASE))
    for name in _SORTED_KNOWN_GGS
    if len(name) >= 2
]


def _match_girl_group_in_title(title, favorite_names=None, group_filter=None):
    """Identifica o girl group / solista feminina no título do vídeo de stage.
    Retorna `(group_name, is_favorite)` ou `(None, False)` se não for GG."""
    if not title:
        return None, False
    if should_reject_item("", title, ""):
        return None, False

    if group_filter:
        pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(group_filter.strip())}(?![A-Za-z0-9])", re.IGNORECASE)
        if pat.search(title) and not is_boy_group_name(group_filter):
            return group_filter.strip(), True
        return None, False

    # 1) Favoritos primeiro (permite grupos nugu / recém-debutados que a usuária favoritou!)
    for fav in favorite_names or []:
        clean_fav = (fav or "").strip()
        if not clean_fav or is_boy_group_name(clean_fav):
            continue
        pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(clean_fav)}(?![A-Za-z0-9])", re.IGNORECASE)
        if pat.search(title):
            return clean_fav, True

    # 2) Catálogo conhecido de girl groups e solistas femininas
    for gg_name, pat in _KNOWN_GG_PATTERNS:
        if pat.search(title):
            return gg_name.upper() if len(gg_name) <= 4 and gg_name.isalpha() else gg_name.title(), False

    return None, False


def _fetch_channel_stages(channel, favorite_names, muted_set, group_filter=None, max_age_days=3):
    ch_id = channel["channel_id"]
    ch_name = channel["name"]
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={ch_id}"
    raw = fetch_bounded_bytes(url, headers=HEADERS, timeout=TIMEOUT)
    if not raw:
        return []

    parsed = feedparser.parse(raw)
    now_ts = time.time()
    cutoff = now_ts - max_age_days * 86400
    out = []

    for entry in (parsed.entries or [])[:25]:
        title = (entry.get("title") or "").strip()
        link = (entry.get("link") or "").strip()
        if not title or not is_safe_http_url(link):
            continue
        if _SKIP_STAGE_RE.search(title):
            continue

        pub_parsed = entry.get("published_parsed") or entry.get("updated_parsed")
        pub_ts = float(calendar.timegm(pub_parsed)) if pub_parsed else now_ts
        if pub_ts < cutoff:
            continue

        matched_group, is_fav = _match_girl_group_in_title(
            title,
            favorite_names=favorite_names,
            group_filter=group_filter,
        )
        if not matched_group:
            continue
        if is_group_muted(matched_group, muted_set):
            continue

        vid_id = entry.get("yt_videoid") or link
        out.append(
            UpdateItem(
                id=stable_item_id("yt_stage", vid_id),
                source="youtube",
                kind="stage",
                group=matched_group,
                title=title,
                url=link,
                summary=title,
                source_name=ch_name,
                published_ts=pub_ts,
                urgent=False,
                is_favorite=is_fav,
            )
        )
    return out


def fetch_recent_gg_stages(
    favorite_groups=None,
    muted_groups=None,
    group_filter=None,
    max_items=8,
    max_age_days=7,
):
    """Busca stages/performances recentes de girl groups no YouTube (para `/stages`)."""
    muted_set = build_muted_set(muted_groups)
    fav_names = [g.get("name") for g in (favorite_groups or []) if g.get("name") and not g.get("paused")]
    all_items = []

    with ThreadPoolExecutor(max_workers=min(6, len(STAGE_CHANNELS))) as pool:
        futs = [
            (ch["name"], pool.submit(_fetch_channel_stages, ch, fav_names, muted_set, group_filter, max_age_days))
            for ch in STAGE_CHANNELS
        ]
        for ch_name, fut in futs:
            try:
                all_items.extend(fut.result())
            except Exception as exc:
                print(f"[youtube_stages] erro em {ch_name}: {safe_error_summary(exc)}")

    # deduplica por ID e ordena (favoritos + mais recentes primeiro)
    seen = set()
    unique = []
    for it in sorted(all_items, key=lambda x: (0 if x.is_favorite else 1, -x.published_ts)):
        if it.id in seen:
            continue
        seen.add(it.id)
        unique.append(it)
        if len(unique) >= max_items:
            break
    return unique


def check_youtube_stages(state, favorite_groups=None, muted_groups=None, max_age_days=3):
    """Versão incremental pra Edição Diária em `main.py` (deduplica em `state["yt_stages_seen"]`)."""
    seen_map = state.setdefault("yt_stages_seen", {}) if isinstance(state, dict) else {}
    items = fetch_recent_gg_stages(
        favorite_groups=favorite_groups,
        muted_groups=muted_groups,
        max_items=12,
        max_age_days=max_age_days,
    )
    now_ts = time.time()
    fresh = []
    for it in items:
        if it.id in seen_map:
            continue
        seen_map[it.id] = now_ts
        fresh.append(it)

    if isinstance(state, dict):
        cutoff = now_ts - SEEN_MAX_AGE_DAYS * 86400
        state["yt_stages_seen"] = {k: ts for k, ts in seen_map.items() if ts >= cutoff}
    return fresh
