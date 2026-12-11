"""Checa uploads novos nos canais do YouTube configurados pros grupos favoritos.

Melhorias desta versão:
- cacheia `uploads_playlist_id` em `state["youtube_playlists"]` (economiza cota);
- guarda conjunto de IDs vistos (em vez de só 1 ID) + filtro de idade, evitando
  renotificar vídeos antigos caso o último vídeo visto seja deletado/privado;
- chama `videos.list` em lote (1 unidade pra até 50 vídeos) pra classificar
  automaticamente MV oficial (urgente!), Teaser, Variety/Vídeo e Short (<= 62s)
  e anexar a thumbnail em alta resolução;
- filtra vídeos de canais de agência (ex: HYBE, JYP, SMTOWN, 1theK) pelo nome
  ou aliases do grupo;
- propaga erro se todos os canais falharem, permitindo o `source_health` funcionar.
"""
from datetime import datetime, timezone
import os
import re
from typing import Any

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from models import UpdateItem, normalize_group_name
from security import safe_error_summary

_youtube_client: Any = None

MAX_PLAYLIST_RESULTS = 10
MAX_SEEN_IDS_PER_CHANNEL = 100
MAX_VIDEO_AGE_DAYS = 7

_ISO_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")
_MV_POSITIVE_RE = re.compile(r"\b(?:m/v|mv|music\s+video)\b", re.IGNORECASE)
_MV_NEGATIVE_RE = re.compile(
    r"\b(?:teaser|behind|making|reaction|shorts?|#shorts?|choreography|"
    r"dance\s+practice|fancam|relay\s+dance|commentary|recording|preview|"
    r"making\s+film|jacket|unpacking)\b",
    re.IGNORECASE,
)
_TEASER_RE = re.compile(
    r"\b(?:teaser|highlight\s+medley|track\s*list|concept\s+film|mood\s+sampler|"
    r"trailer|prologue|spoiler|preview)\b",
    re.IGNORECASE,
)
_SHORT_RE = re.compile(r"(?:#shorts?\b|\bshorts?\b)", re.IGNORECASE)


def _get_client():
    global _youtube_client
    if _youtube_client is not None:
        return _youtube_client
    api_key = os.environ.get("YOUTUBE_API_KEY")
    if not api_key:
        return None
    _youtube_client = build("youtube", "v3", developerKey=api_key, cache_discovery=False)
    return _youtube_client


def _parse_iso_duration(iso_str):
    if not iso_str:
        return 0
    match = _ISO_DURATION_RE.match(iso_str.strip())
    if not match:
        return 0
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


def _parse_published_ts(published_at):
    if not published_at:
        return 0.0
    try:
        dt = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
        return dt.timestamp()
    except Exception:
        return 0.0


def _classify_video(title, duration_seconds):
    """Classifica vídeo em ('mv' | 'short' | 'teaser' | 'video', urgent)."""
    if _SHORT_RE.search(title) or (0 < duration_seconds <= 62):
        return "short", False
    if _MV_POSITIVE_RE.search(title) and not _MV_NEGATIVE_RE.search(title):
        if duration_seconds == 0 or duration_seconds >= 75:
            return "mv", True
    if _TEASER_RE.search(title):
        return "teaser", False
    return "video", False


def _best_thumbnail(snippet):
    thumbs = snippet.get("thumbnails") or {}
    for key in ("maxres", "standard", "high", "medium", "default"):
        url = (thumbs.get(key) or {}).get("url")
        if url:
            return url
    return ""


def _matches_group(group, channel_title, video_title, video_description=""):
    """Se for canal de agência (não bate com o nome do grupo) ou se o usuário
    marcou `youtube_filter_by_name: true`, garante que o vídeo mencione o grupo."""
    names = [group.get("name") or ""] + list(group.get("aliases") or [])
    if group.get("korean_name"):
        names.append(group["korean_name"])
    names = [n.strip() for n in names if n and n.strip()]
    if not names:
        return True

    force_filter = bool(group.get("youtube_filter_by_name", False))
    norm_channel = normalize_group_name(channel_title)
    channel_matches_group = any(
        normalize_group_name(n) in norm_channel or norm_channel in normalize_group_name(n)
        for n in names
        if normalize_group_name(n)
    )

    if not force_filter and (not norm_channel or channel_matches_group):
        return True

    haystack = f"{video_title} {video_description}".lower()
    norm_haystack = normalize_group_name(video_title)
    for n in names:
        if n.lower() in haystack or (normalize_group_name(n) and normalize_group_name(n) in norm_haystack):
            return True
    return False


def find_channel_id(name):
    """Busca o channelId do canal cujo nome mais se aproxima de `name`."""
    youtube = _get_client()
    if youtube is None:
        return None
    try:
        resp = youtube.search().list(part="snippet", q=name, type="channel", maxResults=5).execute()
        items = resp.get("items", [])
        if not items:
            return None

        candidates = [
            item["snippet"]["channelId"]
            for item in items
            if not item["snippet"]["channelTitle"].lower().endswith(" - topic")
        ] or [items[0]["snippet"]["channelId"]]

        if len(candidates) == 1:
            return candidates[0]

        stats_resp = youtube.channels().list(part="statistics", id=",".join(candidates)).execute()
        by_subs = sorted(
            stats_resp.get("items", []),
            key=lambda c: int(c.get("statistics", {}).get("subscriberCount", 0)),
            reverse=True,
        )
        return by_subs[0]["id"] if by_subs else candidates[0]
    except Exception as exc:
        print(f"[youtube] erro ao buscar canal pra '{name}': {safe_error_summary(exc)}")
        return None


def _get_video_details(youtube, video_ids):
    """Enriquece vídeos em lote via videos.list (custa 1 unidade pro lote inteiro)."""
    if not video_ids:
        return {}
    try:
        resp = (
            youtube.videos()
            .list(part="contentDetails,snippet", id=",".join(video_ids[:50]))
            .execute()
        )
        details = {}
        for item in resp.get("items", []):
            vid = item.get("id")
            if not vid:
                continue
            dur = _parse_iso_duration((item.get("contentDetails") or {}).get("duration"))
            snippet = item.get("snippet") or {}
            details[vid] = {
                "duration_seconds": dur,
                "description": snippet.get("description") or "",
                "thumbnail": _best_thumbnail(snippet),
                "channel_title": snippet.get("channelTitle") or "",
            }
        return details
    except Exception as exc:
        print(f"[youtube] aviso: não foi possível enriquecer detalhes dos vídeos: {safe_error_summary(exc)}")
        return {}


def check_youtube(group, state):
    items_out = []
    channel_ids = group.get("youtube_channel_ids") or []
    if not channel_ids:
        return items_out

    youtube = _get_client()
    if youtube is None:
        return items_out

    seen = state.setdefault("youtube", {})
    playlists_cache = state.setdefault("youtube_playlists", {})
    now_ts = datetime.now(timezone.utc).timestamp()

    succeeded = 0
    last_error = None

    for channel_id in channel_ids:
        try:
            uploads_playlist_id = playlists_cache.get(channel_id)
            if not uploads_playlist_id:
                ch_resp = youtube.channels().list(part="contentDetails", id=channel_id).execute()
                ch_items = ch_resp.get("items", [])
                if not ch_items:
                    print(f"[youtube] canal não encontrado: {channel_id}")
                    continue
                uploads_playlist_id = ch_items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
                playlists_cache[channel_id] = uploads_playlist_id

            pl_resp = (
                youtube.playlistItems()
                .list(part="snippet", playlistId=uploads_playlist_id, maxResults=MAX_PLAYLIST_RESULTS)
                .execute()
            )
            succeeded += 1
            videos = pl_resp.get("items", [])
            if not videos:
                continue

            videos = list(reversed(videos))  # cronológica
            ids = [v["snippet"]["resourceId"]["videoId"] for v in videos]

            prev_entry = seen.get(channel_id)
            if prev_entry is None:
                # primeira execução: define baseline sem notificar histórico
                seen[channel_id] = ids[-MAX_SEEN_IDS_PER_CHANNEL:]
                continue

            # compatibilidade com state antigo (string única) e novo (lista de IDs)
            if isinstance(prev_entry, str):
                seen_list = [prev_entry]
                if prev_entry in ids:
                    new_videos = videos[ids.index(prev_entry) + 1 :]
                else:
                    new_videos = [v for v in videos if v["snippet"]["resourceId"]["videoId"] != prev_entry]
            else:
                seen_list = list(prev_entry)
                seen_set = set(seen_list)
                new_videos = [v for v in videos if v["snippet"]["resourceId"]["videoId"] not in seen_set]

            # ignora vídeos antigos se tiver data de publicação (evita reenvio por alteração na playlist)
            recent_new = []
            for v in new_videos:
                pub_ts = _parse_published_ts((v.get("snippet") or {}).get("publishedAt"))
                if pub_ts and (now_ts - pub_ts) > MAX_VIDEO_AGE_DAYS * 86400:
                    continue
                recent_new.append(v)

            new_ids = [v["snippet"]["resourceId"]["videoId"] for v in recent_new]
            details_map = _get_video_details(youtube, new_ids) if new_ids else {}

            for video in recent_new:
                snippet = video.get("snippet") or {}
                title = snippet.get("title") or ""
                video_id = snippet["resourceId"]["videoId"]
                det = details_map.get(video_id, {})
                channel_title = det.get("channel_title") or snippet.get("channelTitle") or ""
                description = det.get("description") or snippet.get("description") or ""

                if not _matches_group(group, channel_title, title, description):
                    continue

                dur = det.get("duration_seconds", 0)
                kind, urgent = _classify_video(title, dur)
                thumb = det.get("thumbnail") or _best_thumbnail(snippet) or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                pub_ts = _parse_published_ts(snippet.get("publishedAt")) or now_ts

                items_out.append(
                    UpdateItem(
                        id=f"youtube:{video_id}",
                        group=group["name"],
                        source="youtube",
                        kind=kind,
                        title=title,
                        url=f"https://www.youtube.com/watch?v={video_id}",
                        summary=title,
                        image_url=thumb,
                        source_name="YouTube",
                        language="en",
                        published_ts=pub_ts,
                        is_favorite=True,
                        urgent=urgent,
                        duration_seconds=dur,
                    )
                )

            merged_seen = list(dict.fromkeys(seen_list + ids))
            seen[channel_id] = merged_seen[-MAX_SEEN_IDS_PER_CHANNEL:]

        except (HttpError, Exception) as exc:
            last_error = exc
            print(f"[youtube] erro pro canal {channel_id}: {safe_error_summary(exc)}")

    if succeeded == 0 and last_error is not None:
        raise RuntimeError(safe_error_summary(last_error))

    return items_out
