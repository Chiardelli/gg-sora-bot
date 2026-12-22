"""Checa notícias novas sobre grupos favoritos via Google News RSS.

Melhorias desta versão:
- busca via `requests.get(timeout=15)` + `feedparser.parse(resp.content)` (sem travar);
- inclui locale `en-US` (além de pt-BR, ko, ja) e usa `korean_name` no locale `ko`
  quando configurado no grupo;
- aumenta a memória de links vistos de 50 para 300 (evita renotificação);
- usa curadoria em LOTE (`curate_favorite_news`): 1 única chamada de IA por grupo
  filtra ruído, deduplica no lote E contra os últimos 3 dias (`activity_log`),
  traduz e resume o fato em pt-BR (acabou o loop de dezenas de chamadas/HTTP 429);
- retorna `list[UpdateItem]` estruturado.
"""
import calendar
from concurrent.futures import ThreadPoolExecutor
import difflib
import html
import re
import time
from urllib.parse import quote

import feedparser

from ai import curate_favorite_news, is_enabled as ai_is_enabled
from gg_filter import should_reject_item
from models import UpdateItem, stable_item_id
from security import fetch_bounded_bytes, is_safe_http_url, safe_error_summary

GOOGLE_NEWS_RSS_URL = "https://news.google.com/rss/search?q={query}&hl={hl}&gl={gl}&ceid={ceid}"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; SoraKpopBot/2.0)"}
TIMEOUT = (5, 10)

LOCALES = [
    {"code": "pt-BR", "hl": "pt-BR", "gl": "BR", "ceid": "BR:pt", "needs_translation": False},
    {"code": "en-US", "hl": "en-US", "gl": "US", "ceid": "US:en", "needs_translation": True},
    {"code": "ko", "hl": "ko", "gl": "KR", "ceid": "KR:ko", "needs_translation": True},
    {"code": "ja", "hl": "ja", "gl": "JP", "ceid": "JP:ja", "needs_translation": True},
]

ENTRIES_PER_LOCALE = 8
TITLE_SIMILARITY_THRESHOLD = 0.7
MAX_NEWS_AGE_DAYS = 3
MAX_SEEN_LINKS = 300

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _clean_snippet(raw):
    if not raw:
        return ""
    text = html.unescape(_HTML_TAG_RE.sub(" ", str(raw)))
    return re.sub(r"\s+", " ", text).strip()[:280]


def _query_for_locale(group, locale_code):
    if locale_code == "ko" and group.get("korean_name"):
        return group["korean_name"]
    if locale_code == "ja" and group.get("japanese_name"):
        return group["japanese_name"]
    return group.get("google_news_query")


def _fetch_locale(query, locale, http_cache_snapshot=None):
    url = GOOGLE_NEWS_RSS_URL.format(
        query=quote(query), hl=locale["hl"], gl=locale["gl"], ceid=locale["ceid"]
    )
    local_cache = {}
    if isinstance(http_cache_snapshot, dict) and url in http_cache_snapshot:
        local_cache[url] = dict(http_cache_snapshot[url])

    raw_bytes = fetch_bounded_bytes(url, headers=HEADERS, timeout=TIMEOUT, http_cache=local_cache)
    if raw_bytes is None:
        return [], local_cache

    feed = feedparser.parse(raw_bytes)

    raw_entries = feed.entries[:ENTRIES_PER_LOCALE] if feed.entries else []
    results = []
    for e in raw_entries:
        link = (e.get("link") or "").strip()
        if not is_safe_http_url(link):
            continue
        source_obj = e.get("source")
        source_name = (
            source_obj.get("title") if isinstance(source_obj, dict) else getattr(source_obj, "title", None)
        ) or "Google News"
        results.append(
            {
                "title": (e.get("title") or "").strip(),
                "link": link,
                "summary": _clean_snippet(e.get("summary") or e.get("description") or ""),
                "published_parsed": e.get("published_parsed"),
                "locale": locale["code"],
                "needs_translation": locale["needs_translation"],
                "source_name": source_name,
            }
        )
    return results, local_cache


def _dedup_by_link(entries):
    kept = []
    seen_links = set()
    for entry in entries:
        link = entry.get("link")
        if not link or link in seen_links:
            continue
        seen_links.add(link)
        kept.append(entry)
    return kept


def _is_recent(entry):
    published = entry.get("published_parsed")
    if not published:
        return True
    age_seconds = time.time() - calendar.timegm(published)
    return age_seconds <= MAX_NEWS_AGE_DAYS * 86400


def _dedup_by_title(entries):
    kept = []
    kept_titles = []
    for entry in entries:
        title = (entry.get("title") or "").strip().lower()
        if any(
            difflib.SequenceMatcher(None, title, seen_title).ratio() >= TITLE_SIMILARITY_THRESHOLD
            for seen_title in kept_titles
        ):
            continue
        kept.append(entry)
        kept_titles.append(title)
    return kept


def _recent_briefs_for_group(state, group_name, max_age_days=3):
    cutoff = time.time() - max_age_days * 86400
    target = group_name.strip().lower()
    briefs = []
    for entry in state.get("activity_log") or []:
        if entry.get("ts", 0) >= cutoff and (entry.get("group") or "").strip().lower() == target:
            brief = entry.get("brief") or entry.get("text") or ""
            if brief:
                briefs.append(brief[:220])
    for pending in state.get("pending_edition") or []:
        if (pending.get("group") or "").strip().lower() == target:
            brief = pending.get("summary") or pending.get("title") or ""
            if brief:
                briefs.append(brief[:220])
    return briefs


def check_google_news(group, state):
    items_out = []
    query = group.get("google_news_query")
    if not query:
        return items_out

    seen = state.setdefault("google_news", {})
    cache = state.setdefault("ai_cache", {})
    http_cache = state.setdefault("http_cache", {})
    cache_snapshot = dict(http_cache)
    key = group["name"]
    is_first_run = key not in seen
    previously_seen = seen.get(key, [])
    previously_seen_set = set(previously_seen)

    locale_tasks = []
    for locale in LOCALES:
        locale_query = _query_for_locale(group, locale["code"])
        if locale_query:
            locale_tasks.append((locale_query, locale))

    raw_entries = []
    succeeded = 0
    last_error = None
    with ThreadPoolExecutor(max_workers=min(4, len(locale_tasks) or 1)) as pool:
        futures = [
            (lq, loc, pool.submit(_fetch_locale, lq, loc, cache_snapshot))
            for lq, loc in locale_tasks
        ]
        for locale_query, locale, fut in futures:
            try:
                fetched, updated_meta = fut.result()
                raw_entries.extend(fetched)
                http_cache.update(updated_meta)
                succeeded += 1
            except Exception as exc:
                last_error = exc
                print(f"[google_news] erro ao buscar '{locale_query}' ({locale['code']}): {safe_error_summary(exc)}")

    if succeeded == 0 and last_error is not None:
        raise RuntimeError(safe_error_summary(last_error))

    entries = _dedup_by_link(raw_entries)
    entries = [e for e in entries if _is_recent(e)]
    current_links = [e.get("link") for e in entries if e.get("link")]

    if not is_first_run:
        new_entries = [e for e in entries if e.get("link") and e["link"] not in previously_seen_set]
        new_entries = _dedup_by_title(new_entries)

        now = time.time()
        candidates = []
        for e in new_entries:
            title = e.get("title") or "Notícia nova"
            snippet = e.get("summary") or title
            if should_reject_item(group["name"], title, snippet, allow_if_favorite=True):
                continue
            pub_ts = calendar.timegm(e["published_parsed"]) if e.get("published_parsed") else now
            candidates.append(
                UpdateItem(
                    id=stable_item_id("gnews", e["link"]),
                    group=group["name"],
                    source="google_news",
                    kind="news",
                    title=title,
                    url=e["link"],
                    summary=snippet,
                    source_name=e.get("source_name") or "Google News",
                    language=e.get("locale") or "pt-BR",
                    published_ts=float(pub_ts),
                    is_favorite=True,
                    urgent=False,
                )
            )

        if candidates:
            if ai_is_enabled():
                recent_briefs = _recent_briefs_for_group(state, group["name"])
                curated = curate_favorite_news(
                    group["name"],
                    candidates,
                    recent_briefs=recent_briefs,
                    cache=cache,
                )
            else:
                curated = None

            if curated is not None:
                dup_counts = {}
                for c in curated:
                    dup_of = c.get("duplicate_of")
                    if dup_of is not None:
                        dup_counts[dup_of] = dup_counts.get(dup_of, 0) + 1

                for c in curated:
                    if not c.get("keep"):
                        continue
                    idx = c["index"]
                    item = candidates[idx]
                    item.kind = c.get("kind") or "news"
                    item.urgent = bool(c.get("urgent", False)) and item.kind in ("mv", "release")
                    if c.get("pt_summary"):
                        item.summary = c["pt_summary"]
                    item.extra_sources_count = dup_counts.get(idx, 0)
                    items_out.append(item)
            else:
                # fallback sem IA: mantém em ordem cronológica com título limpo
                for item in reversed(candidates):
                    item.summary = item.title
                    items_out.append(item)

    merged = current_links + [l for l in previously_seen if l not in set(current_links)]
    seen[key] = merged[:MAX_SEEN_LINKS]

    return items_out
