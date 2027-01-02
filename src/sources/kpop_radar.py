"""Radar Geral de Girl Groups (Camada 1): monitora fontes agregadoras da cena
K-pop (Soompi RSS, NME K-pop RSS e Reddit r/kpop) com pouquíssimas requisições
e usa a IA em lote para:
- cobrir TODOS os girl groups ativos e novos debuts automaticamente;
- descartar 100% de boy groups e solistas masculinos;
- respeitar a lista de grupos silenciados (/mute);
- evitar repetições comparando contra o histórico dos últimos 3 dias.
"""
import calendar
from concurrent.futures import ThreadPoolExecutor
import difflib
import html
import re
import time

import feedparser

from ai import curate_radar_items, is_enabled as ai_is_enabled
from config import build_muted_set, is_group_muted
from gg_filter import is_known_girl_group, should_reject_item
from models import UpdateItem, normalize_group_name, stable_item_id
from security import fetch_bounded_bytes, is_safe_http_url, safe_error_summary

RADAR_FEEDS = [
    {
        "name": "Soompi",
        "source": "kpop_rss",
        "url": "https://www.soompi.com/feed",
        "max_entries": 25,
        "optional": False,
    },
    {
        "name": "Google News GG",
        "source": "kpop_rss",
        "url": "https://news.google.com/rss/search?q=kpop+girl+group+when:2d&hl=en-US&gl=US&ceid=US:en",
        "max_entries": 20,
        "optional": True,
    },
    {
        "name": "Google News BR",
        "source": "kpop_rss",
        "url": "https://news.google.com/rss/search?q=kpop+girl+group+OR+comeback+when:2d&hl=pt-BR&gl=BR&ceid=BR:pt-419",
        "max_entries": 15,
        "optional": True,
    },
    {
        "name": "Koreaboo",
        "source": "kpop_rss",
        "url": "https://www.koreaboo.com/feed/",
        "max_entries": 15,
        "optional": True,
    },
    {
        "name": "AsianJunkie",
        "source": "kpop_rss",
        "url": "https://www.asianjunkie.com/feed/",
        "max_entries": 15,
        "optional": True,
    },
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; SoraKpopBot/2.0; +https://github.com/Chiardelli/gg-sora-bot)"
}
TIMEOUT = (5, 10)
MAX_RADAR_AGE_DAYS = 2
SEEN_MAX_AGE_DAYS = 14
TITLE_SIMILARITY_THRESHOLD = 0.72
RADAR_AI_CHUNK_SIZE = 20

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_IMG_SRC_RE = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)
_REDDIT_RELEVANT_TAG_RE = re.compile(
    r"\[(?:mv|m/v|teaser|image teaser|mv teaser|comeback|debut|news|album discussion|audio|performance|variety|highlight medley|tracklist)\]",
    re.IGNORECASE,
)


def _clean_html_snippet(raw_text, max_len=350):
    if not raw_text:
        return ""
    text = html.unescape(_HTML_TAG_RE.sub(" ", str(raw_text)))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _extract_image_url(entry):
    for field in ("media_thumbnail", "media_content"):
        media = entry.get(field)
        if isinstance(media, list) and media:
            url = media[0].get("url")
            if is_safe_http_url(url):
                return url
    for enc in entry.get("enclosures") or []:
        if str(enc.get("type", "")).startswith("image/") and is_safe_http_url(enc.get("href")):
            return enc["href"]
    for html_field in ("summary", "description"):
        raw = entry.get(html_field) or ""
        match = _IMG_SRC_RE.search(raw)
        if match:
            candidate = html.unescape(match.group(1))
            if is_safe_http_url(candidate):
                return candidate
    return ""


def _entry_published_ts(entry):
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return 0.0
    try:
        return float(calendar.timegm(parsed))
    except Exception:
        return 0.0


def _fetch_feed(feed_cfg, http_cache_snapshot=None):
    local_cache = {}
    if isinstance(http_cache_snapshot, dict) and feed_cfg["url"] in http_cache_snapshot:
        local_cache[feed_cfg["url"]] = dict(http_cache_snapshot[feed_cfg["url"]])

    raw_bytes = fetch_bounded_bytes(
        feed_cfg["url"],
        headers=HEADERS,
        timeout=TIMEOUT,
        http_cache=local_cache,
    )
    if raw_bytes is None:
        # 304 Not Modified: nada mudou desde a última consulta
        return [], local_cache

    parsed = feedparser.parse(raw_bytes)
    entries = parsed.entries[: feed_cfg.get("max_entries", 20)] if parsed.entries else []
    results = []
    now = time.time()

    for entry in entries:
        title = (entry.get("title") or "").strip()
        link = (entry.get("link") or "").strip()
        if not title or not is_safe_http_url(link):
            continue

        # no r/kpop, foca nos posts com flairs estruturados de conteúdo relevante
        if feed_cfg["source"] == "reddit" and not _REDDIT_RELEVANT_TAG_RE.search(title):
            continue

        pub_ts = _entry_published_ts(entry)
        if pub_ts and (now - pub_ts) > MAX_RADAR_AGE_DAYS * 86400:
            continue

        raw_summary = entry.get("summary") or entry.get("description") or ""
        snippet = _clean_html_snippet(raw_summary)

        # pré-filtro determinístico: descarta boy groups (ex: Stray Kids) e fofoca tosca antes mesmo da IA!
        if should_reject_item("", title, snippet):
            continue

        image_url = _extract_image_url(entry)

        item_id = stable_item_id(feed_cfg["source"], link)
        results.append(
            UpdateItem(
                id=item_id,
                group="",
                source=feed_cfg["source"],
                kind="buzz" if feed_cfg["source"] == "reddit_buzz" else "news",
                title=title,
                url=link,
                summary=snippet,
                image_url=image_url,
                source_name=feed_cfg["name"],
                language="en",
                published_ts=pub_ts or now,
                is_favorite=False,
                urgent=False,
            )
        )
    return results, local_cache


def _dedup_candidates(items):
    kept = []
    seen_urls = set()
    seen_titles = []
    for it in items:
        if it.url in seen_urls:
            continue
        norm_title = it.title.strip().lower()
        if any(
            difflib.SequenceMatcher(None, norm_title, prev).ratio() >= TITLE_SIMILARITY_THRESHOLD
            for prev in seen_titles
        ):
            continue
        seen_urls.add(it.url)
        seen_titles.append(norm_title)
        kept.append(it)
    return kept


def _recent_briefs_from_state(state, max_age_days=3):
    cutoff = time.time() - max_age_days * 86400
    briefs = []
    for entry in state.get("activity_log") or []:
        if entry.get("ts", 0) >= cutoff:
            brief = entry.get("brief") or entry.get("text") or ""
            if brief:
                briefs.append(brief[:220])
    for pending in state.get("pending_edition") or []:
        brief = pending.get("summary") or pending.get("title") or ""
        grp = pending.get("group") or ""
        if brief:
            briefs.append(f"{grp} — {brief}" if grp else brief)
    return briefs


def _prune_radar_seen(seen_map):
    cutoff = time.time() - SEEN_MAX_AGE_DAYS * 86400
    return {k: ts for k, ts in seen_map.items() if ts >= cutoff}


def _fallback_without_ai(candidates, favorite_groups, muted_groups):
    """Sem IA disponível, mantém apenas itens que mencionem explicitamente um
    grupo favorito (e que passem no filtro rígido anti-boygroup/anti-fofoca)."""
    kept = []
    fav_pairs = []
    for g in favorite_groups or []:
        if g.get("paused"):
            continue
        name = g.get("name") or ""
        aliases = [name] + list(g.get("aliases") or [])
        fav_pairs.append((name, [a.lower() for a in aliases if a]))

    for it in candidates:
        if should_reject_item(it.group, it.title, it.summary):
            continue
        haystack = f"{it.title} {it.summary}".lower()
        matched_fav = None
        for canonical, aliases in fav_pairs:
            if any(alias in haystack for alias in aliases):
                matched_fav = canonical
                break

        if matched_fav:
            if is_group_muted(matched_fav, muted_groups):
                continue
            it.group = matched_fav
            it.is_favorite = True
            if "[mv]" in haystack or "music video" in haystack:
                it.kind = "mv"
                it.urgent = True
            kept.append(it)
    return kept


def check_kpop_radar(state, favorite_groups=None, muted_groups=None, settings=None, feeds=None):
    """Coleta novidades das fontes agregadoras da cena K-pop, filtra estritamente
    para girl groups (+ solistas femininas conforme settings) e devolve
    `list[UpdateItem]`."""
    settings = settings or {}
    if not settings.get("radar_enabled", True):
        return []

    feed_list = feeds if feeds is not None else RADAR_FEEDS
    is_first_run = "radar_seen" not in state
    seen_map = state.setdefault("radar_seen", {})
    http_cache = state.setdefault("http_cache", {})
    cache_snapshot = dict(http_cache)

    raw_items = []
    succeeded = 0
    last_error = None

    if len(feed_list) <= 1:
        for feed_cfg in feed_list:
            try:
                fetched, updated_meta = _fetch_feed(feed_cfg, cache_snapshot)
                raw_items.extend(fetched)
                http_cache.update(updated_meta)
                succeeded += 1
            except Exception as exc:
                last_error = exc
                print(f"[kpop_radar] erro ao consultar {feed_cfg['name']}: {safe_error_summary(exc)}")
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(feed_list))) as pool:
            futures = [(cfg, pool.submit(_fetch_feed, cfg, cache_snapshot)) for cfg in feed_list]
            for feed_cfg, fut in futures:
                try:
                    fetched, updated_meta = fut.result()
                    raw_items.extend(fetched)
                    http_cache.update(updated_meta)
                    succeeded += 1
                except Exception as exc:
                    last_error = exc
                    print(f"[kpop_radar] erro ao consultar {feed_cfg['name']}: {safe_error_summary(exc)}")

    if succeeded == 0 and last_error is not None:
        raise RuntimeError(f"Todos os feeds do Radar falharam: {safe_error_summary(last_error)}")

    now = time.time()
    candidates = [it for it in _dedup_candidates(raw_items) if it.id not in seen_map]

    # marca todos os itens coletados como vistos (mesmo os descartados como boy group,
    # pra não reprocessar nas próximas horas)
    for it in raw_items:
        seen_map[it.id] = now
    state["radar_seen"] = _prune_radar_seen(seen_map)

    if is_first_run or not candidates:
        return []

    fav_names = [g.get("name") for g in (favorite_groups or []) if g.get("name") and not g.get("paused")]
    fav_norm_map = {normalize_group_name(n): n for n in fav_names}
    muted_list = list(muted_groups or [])
    muted_set = build_muted_set(muted_list)

    if not ai_is_enabled():
        return _fallback_without_ai(candidates, favorite_groups, muted_set)

    recent_briefs = _recent_briefs_from_state(state)
    cache = state.setdefault("ai_cache", {})
    include_solos = settings.get("include_female_soloists", True)

    # chunking em lotes de até RADAR_AI_CHUNK_SIZE (20) pra evitar prompts gigantes
    # ou truncamento de JSON em dias de pico
    results = []
    for start in range(0, len(candidates), RADAR_AI_CHUNK_SIZE):
        chunk = candidates[start : start + RADAR_AI_CHUNK_SIZE]
        curated = curate_radar_items(
            chunk,
            favorite_names=fav_names,
            muted_names=muted_list,
            recent_briefs=recent_briefs,
            include_female_soloists=include_solos,
            cache=cache,
        )

        if curated is None:
            results.extend(_fallback_without_ai(chunk, favorite_groups, muted_set))
            continue

        dup_counts = {}
        for entry in curated:
            dup_of = entry.get("duplicate_of")
            if dup_of is not None:
                dup_counts[dup_of] = dup_counts.get(dup_of, 0) + 1

        for entry in curated:
            if not entry.get("keep"):
                continue
            idx = entry["index"]
            item = chunk[idx]
            group_name = entry.get("group") or item.group
            norm_g = normalize_group_name(group_name)
            is_fav = norm_g in fav_norm_map

            # pós-filtro determinístico: bloqueia qualquer boy group ou fofoca tosca
            if is_group_muted(group_name, muted_set) or should_reject_item(
                group_name,
                item.title,
                entry.get("pt_summary") or item.summary,
                allow_if_favorite=is_fav or is_known_girl_group(group_name),
            ):
                continue

            if is_fav:
                item.group = fav_norm_map[norm_g]
                item.is_favorite = True
            else:
                item.group = group_name
                item.is_favorite = False

            item.kind = entry.get("kind") or "news"
            item.urgent = bool(entry.get("urgent", False)) and item.kind in ("mv", "release")
            if entry.get("pt_summary"):
                item.summary = entry["pt_summary"]
            item.extra_sources_count = dup_counts.get(idx, 0)
            results.append(item)
            recent_briefs.append(item.brief_text())

    return results
