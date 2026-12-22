"""Checa lançamentos novos (álbuns/singles) na API pública do iTunes pros grupos
favoritos.

Melhorias desta versão:
- guarda lista de `collectionId` vistos + janela de 14 dias (evita despejar
  toda a discografia antiga caso o último álbum seja removido/alterado);
- retorna `UpdateItem` estruturado com capa em alta resolução (600x600) e links
  rápidos pro Spotify e YouTube Music além do Apple Music;
- marca todo álbum/single novo como `urgent=True` (plantão imediato!);
- propaga falha quando todos os artistas falham (ativa o `source_health`).
"""
from datetime import datetime, timezone
from urllib.parse import quote_plus

import requests

from models import UpdateItem
from security import get_http_session

ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup"
ITUNES_SEARCH_URL = "https://itunes.apple.com/search"

MAX_RELEASE_AGE_DAYS = 14
MAX_SEEN_IDS = 120


def find_artist_id(name):
    """Busca o artistId numérico do artista cujo nome mais se aproxima de `name`."""
    try:
        resp = get_http_session().get(
            ITUNES_SEARCH_URL,
            params={"term": name, "entity": "musicArtist", "limit": 5},
            timeout=(5, 10),
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
        if not results:
            return None

        for artist in results:
            artist_id = str(artist["artistId"])
            if _has_releases(artist_id):
                return artist_id

        return str(results[0]["artistId"])
    except Exception as exc:
        print(f"[itunes] erro ao buscar artista pra '{name}': {exc}")
        return None


def _has_releases(artist_id):
    try:
        resp = get_http_session().get(
            ITUNES_LOOKUP_URL,
            params={"id": artist_id, "entity": "album", "limit": 1},
            timeout=(5, 10),
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
        return any(r.get("wrapperType") == "collection" for r in results)
    except Exception:
        return False


def _release_sort_key(album):
    return album.get("releaseDate") or "0000-00-00"


def _parse_release_ts(release_date):
    if not release_date:
        return 0.0
    try:
        dt = datetime.fromisoformat(release_date.replace("Z", "+00:00"))
        return dt.timestamp()
    except Exception:
        return 0.0


def _high_res_artwork(album):
    url = album.get("artworkUrl100") or album.get("artworkUrl60") or ""
    if not url:
        return ""
    return url.replace("100x100bb", "600x600bb").replace("60x60bb", "600x600bb")


def find_album_artwork(query):
    """Busca a capa em alta resolução (600x600) de um álbum no iTunes pra
    ilustrar o início do modo /album."""
    q = (query or "").strip()
    if not q:
        return ""
    try:
        resp = get_http_session().get(
            ITUNES_SEARCH_URL,
            params={"term": q, "entity": "album", "limit": 3},
            timeout=(5, 8),
        )
        resp.raise_for_status()
        results = resp.json().get("results") or []
        for r in results:
            art = _high_res_artwork(r)
            if art:
                return art
    except Exception:
        pass
    return ""


def check_itunes(group, state):
    items_out = []
    artist_ids = group.get("itunes_artist_ids") or []
    if not artist_ids:
        return items_out

    seen = state.setdefault("itunes", {})
    now_ts = datetime.now(timezone.utc).timestamp()

    succeeded = 0
    last_error = None

    for artist_id in artist_ids:
        key = str(artist_id)
        try:
            resp = get_http_session().get(
                ITUNES_LOOKUP_URL,
                params={"id": artist_id, "entity": "album", "limit": 50},
                timeout=(5, 10),
            )
            resp.raise_for_status()
            succeeded += 1
            data = resp.json()
            items = [r for r in data.get("results", []) if r.get("wrapperType") == "collection"]
            if not items:
                continue

            items.sort(key=_release_sort_key)  # mais antigo -> mais novo
            ids = [str(a["collectionId"]) for a in items]

            prev_entry = seen.get(key)
            if prev_entry is None:
                seen[key] = ids[-MAX_SEEN_IDS:]
                continue

            # compatibilidade com state antigo (string única) e novo (lista de IDs)
            if isinstance(prev_entry, str):
                seen_list = [prev_entry]
                if prev_entry in ids:
                    new_albums = items[ids.index(prev_entry) + 1 :]
                else:
                    new_albums = [a for a in items if str(a["collectionId"]) != prev_entry]
            else:
                seen_list = list(prev_entry)
                seen_set = set(seen_list)
                new_albums = [a for a in items if str(a["collectionId"]) not in seen_set]

            for album in new_albums:
                rel_ts = _parse_release_ts(album.get("releaseDate"))
                # protege contra renotificação de discografia antiga se ID sair da janela
                if rel_ts and (now_ts - rel_ts) > MAX_RELEASE_AGE_DAYS * 86400:
                    continue

                name = album.get("collectionName", "")
                apple_url = album.get("collectionViewUrl", "")
                track_count = album.get("trackCount") or 0
                label = "single" if track_count <= 3 else "álbum"
                track_note = f"{label.capitalize()} com {track_count} faixa{'s' if track_count != 1 else ''}" if track_count else f"Novo {label}"

                q = quote_plus(f"{group['name']} {name}".strip())
                items_out.append(
                    UpdateItem(
                        id=f"itunes:{album['collectionId']}",
                        group=group["name"],
                        source="itunes",
                        kind="release",
                        title=name,
                        url=apple_url,
                        summary=track_note,
                        image_url=_high_res_artwork(album),
                        source_name="Apple Music",
                        language="en",
                        published_ts=rel_ts or now_ts,
                        is_favorite=True,
                        urgent=True,
                        extra_links={
                            "spotify": f"https://open.spotify.com/search/{q}",
                            "youtube_music": f"https://music.youtube.com/search?q={q}",
                            "apple_music": apple_url,
                        },
                    )
                )

            merged_seen = list(dict.fromkeys(seen_list + ids))
            seen[key] = merged_seen[-MAX_SEEN_IDS:]

        except Exception as exc:
            last_error = exc
            print(f"[itunes] erro pro artista {artist_id}: {exc}")

    if succeeded == 0 and last_error is not None:
        raise last_error

    return items_out
