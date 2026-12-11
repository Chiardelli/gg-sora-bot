"""Checa o Top 100 do Melon pros grupos favoritos com cache por execução,
proteção contra quebra silenciosa de HTML e cooldown anti-spam (#100/#101).

Só notifica:
- estreia/retorno no Top 100 (quando a música não foi vista nos últimos 7 dias);
- marcos relevantes: entrada inédita no Top 10 ou chegada ao #1.
"""
import re
import time

import requests

from models import UpdateItem
from security import get_http_session

MELON_CHART_URL = "https://www.melon.com/chart/index.htm"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; SoraKpopBot/2.0)"}

ROW_RE = re.compile(r'data-song-no="(\d+)"(.*?)(?=data-song-no="|\Z)', re.S)
RANK_RE = re.compile(r'<span class="rank ">(\d+)</span>')
ARTIST_ID_RE = re.compile(r'/artist/detail\.htm\?artistId=(\d+)')
TITLE_RE = re.compile(r'title="([^"]+) 재생"')

REENTRY_COOLDOWN_DAYS = 7
STATE_PRUNE_DAYS = 30

# cache em memória pra baixar o HTML do Melon apenas 1 vez por execução
_run_cache = {"ts": 0.0, "entries": None}
_RUN_CACHE_TTL_SECONDS = 300


def clear_chart_cache():
    """Limpa o cache em memória (útil em testes)."""
    _run_cache["ts"] = 0.0
    _run_cache["entries"] = None


def _parse_chart(html):
    entries = []
    seen_song_ids = set()
    for song_id, block in ROW_RE.findall(html):
        if song_id in seen_song_ids:
            continue
        rank = RANK_RE.search(block)
        artist_id = ARTIST_ID_RE.search(block)
        title = TITLE_RE.search(block)
        if not (rank and artist_id and title):
            continue
        seen_song_ids.add(song_id)
        entries.append(
            {
                "song_id": song_id,
                "rank": int(rank.group(1)),
                "artist_id": artist_id.group(1),
                "title": title.group(1),
            }
        )
    return entries


def _fetch_chart_entries():
    now = time.time()
    if _run_cache["entries"] is not None and (now - _run_cache["ts"]) < _RUN_CACHE_TTL_SECONDS:
        return _run_cache["entries"]

    resp = get_http_session().get(MELON_CHART_URL, headers=HEADERS, timeout=(5, 10))
    resp.raise_for_status()
    entries = _parse_chart(resp.text)
    if not entries:
        raise RuntimeError("Melon HTML parse retornou 0 músicas (possível mudança de layout)")

    _run_cache["ts"] = now
    _run_cache["entries"] = entries
    return entries


def _normalize_seen_songs(raw_entry, now):
    """Converte state legado (lista de song_ids) pro formato rico com cooldown e marcos."""
    if isinstance(raw_entry, dict):
        return dict(raw_entry)
    normalized = {}
    for song_id in raw_entry or []:
        normalized[str(song_id)] = {
            "first_seen": now,
            "last_seen": now,
            "best_rank": 100,
            "notified_top10": False,
            "notified_no1": False,
        }
    return normalized


def check_melon(group, state):
    items_out = []
    artist_id = group.get("melon_artist_id")
    if not artist_id:
        return items_out

    key = str(artist_id)
    seen = state.setdefault("melon", {})
    now = time.time()

    entries = _fetch_chart_entries()  # propaga exceção pro source_health
    artist_entries = [e for e in entries if e["artist_id"] == key]

    is_first_run = key not in seen
    song_history = _normalize_seen_songs(seen.get(key), now)

    for entry in artist_entries:
        sid = entry["song_id"]
        rank = entry["rank"]
        title = entry["title"]
        record = song_history.get(sid)

        if is_first_run:
            song_history[sid] = {
                "first_seen": now,
                "last_seen": now,
                "best_rank": rank,
                "notified_top10": rank <= 10,
                "notified_no1": rank == 1,
            }
            continue

        notify_reason = None
        if record is None or (now - record.get("last_seen", 0)) > REENTRY_COOLDOWN_DAYS * 86400:
            notify_reason = f'"{title}" entrou no Top 100 do Melon em #{rank}'
            record = {
                "first_seen": now,
                "last_seen": now,
                "best_rank": rank,
                "notified_top10": rank <= 10,
                "notified_no1": rank == 1,
            }
        else:
            record["last_seen"] = now
            if rank < record.get("best_rank", 100):
                record["best_rank"] = rank
            if rank == 1 and not record.get("notified_no1"):
                notify_reason = f'"{title}" chegou ao #1 no Melon Top 100!'
                record["notified_no1"] = True
                record["notified_top10"] = True
            elif rank <= 10 and not record.get("notified_top10"):
                notify_reason = f'"{title}" subiu pro Top 10 do Melon (#{rank})'
                record["notified_top10"] = True

        song_history[sid] = record

        if notify_reason:
            items_out.append(
                UpdateItem(
                    id=f"melon:{sid}:{rank}",
                    group=group["name"],
                    source="melon",
                    kind="chart",
                    title=title,
                    url="https://www.melon.com/chart/index.htm",
                    summary=notify_reason,
                    source_name="Melon",
                    language="ko",
                    published_ts=now,
                    is_favorite=True,
                    urgent=False,
                )
            )

    # poda músicas que sumiram do chart há mais de 30 dias
    cutoff = now - STATE_PRUNE_DAYS * 86400
    seen[key] = {sid: rec for sid, rec in song_history.items() if rec.get("last_seen", 0) >= cutoff}
    return items_out
