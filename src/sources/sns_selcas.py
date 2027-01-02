"""Coleta selcas NOVAS, atualizações de Bubble/Weverse/Fromm e interações
divertidas de girl groups e solistas femininas via subreddits dedicados do
Reddit — entregando a FOTO em si no Telegram (sem link pro Instagram/Twitter)
com legenda natural traduzida pela Sora.

Diferenciação rigorosa de selca NOVA vs foto antiga:
1. Extrai o prefixo `YYMMDD` (padrão oficial dos subreddits de K-pop, ex: `261222`)
   e descarta qualquer data com mais de 2 dias (barra throwbacks repostados hoje!);
2. Bloqueia termos de não-selca (throwback, predebut, fanart, meme, merch, edit);
3. Valida data de publicação do feed RSS (<= 48h) e deduplica em `state["selca_seen"]`;
4. Filtra 100% boy groups e fofoca tosca via `gg_filter`.
"""
import calendar
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import html
import re
import time

import feedparser

from ai import LITE_MODEL, get_system_prompt, generate_text, is_enabled as ai_is_enabled
from config import build_muted_set, is_group_muted
from gg_filter import should_reject_item
from models import normalize_group_name, stable_item_id
from security import fetch_bounded_bytes, is_safe_http_url, safe_error_summary
from sources.reddit_auth import fetch_reddit_oauth_json, is_reddit_oauth_enabled

HEADERS = {
    "User-Agent": "python:sora-kpop-bot:v3.0 (by /u/sora_gg_bot)"
}
TIMEOUT = (5, 10)
MAX_SELCA_AGE_DAYS = 4
SEEN_MAX_AGE_DAYS = 14

# Mapeamento automático de girl groups/solistas -> subreddit oficial de fãs
KNOWN_GG_SUBREDDITS = {
    "ive": "IVE",
    "aespa": "Aespa",
    "redvelvet": "red_velvet",
    "twice": "twice",
    "lesserafim": "lesserafim",
    "illit": "illit",
    "gfriend": "GFRIEND",
    "dreamcatcher": "dreamcatcher",
    "iu": "aiyu",
    "nmixx": "NMIXX",
    "itzy": "ITZY",
    "stayc": "STAYC",
    "triples": "triples",
    "kissoflife": "kissoflife",
    "babymonster": "BABYMONSTER",
    "fromis9": "Fromis",
    "loona": "LOONA",
    "newjeans": "NewJeans",
    "mamamoo": "mamamoo",
    "blackpink": "BlackPink",
    "taeyeon": "SNSD",
    "girlsgeneration": "SNSD",
    "billlie": "BILLLIE",
    "purplekiss": "PurpleKiss",
    "rescene": "RESCENE",
    "kiiikiii": "KiiiKiii",
    "hearts2hearts": "Hearts2Hearts",
}

DEFAULT_RADAR_SUBREDDITS = [
    ("IVE", "IVE"),
    ("aespa", "Aespa"),
    ("Red Velvet", "red_velvet"),
    ("LE SSERAFIM", "lesserafim"),
    ("ILLIT", "illit"),
    ("IU", "aiyu"),
]

_YYMMDD_RE = re.compile(r"\b(\d{2})(\d{2})(\d{2})\b")
_REJECT_POST_RE = re.compile(
    r"\b(?:throwback|tbt|predebut|pre-debut|fanart|fan\s*art|meme|shitpost|"
    r"merch|photocard|wts|wtb|wtt|wallpaper|edit|fmv|poll|question|help|"
    r"weekly\s+discussion|free-for-all|megathread|ticket|sell|buy)\b",
    re.IGNORECASE,
)
_ACCEPT_SNS_RE = re.compile(
    r"\b(?:instagram|insta|ig\b|weverse|bubble|fromm|twitter|x\s+update|"
    r"sns|update|selca|selfie|story|stories|photo|pics|behind|tiktok|live|"
    r"cute|funny|interaction|message|chat)\b",
    re.IGNORECASE,
)
_BUBBLE_OR_FUN_RE = re.compile(
    r"\b(?:bubble|weverse|fromm|message|chat|funny|cute|interaction|translation|trans)\b",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_IMG_SRC_RE = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)
_DIRECT_IMG_RE = re.compile(r'href=["\'](https://i\.redd\.it/[^"\']+\.(?:jpg|jpeg|png|webp))["\']', re.IGNORECASE)


def parse_yymmdd_date(title):
    """Extrai a data `YYMMDD` do título de posts de K-pop no Reddit (ex: `261222` -> 2026-12-22).
    Retorna `date` ou `None` se não houver data válida."""
    if not title:
        return None
    m = _YYMMDD_RE.search(title)
    if not m:
        return None
    yy, mm, dd = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        return date(2000 + yy, mm, dd)
    except ValueError:
        return None


def is_fresh_selca_post(title, published_ts=0.0, today_date=None):
    """Valida se o post é uma atualização/selca/Bubble NOVA (não throwback nem lixo)."""
    if not title or _REJECT_POST_RE.search(title):
        return False

    ref_today = today_date if today_date is not None else datetime.now(timezone(timedelta(hours=-3))).date()

    # 1) Se o título tem data YYMMDD, exige que seja recente (<= MAX_SELCA_AGE_DAYS)
    title_date = parse_yymmdd_date(title)
    if title_date is not None:
        delta = (ref_today - title_date).days
        if delta > MAX_SELCA_AGE_DAYS or delta < -1:
            return False
    elif not _ACCEPT_SNS_RE.search(title):
        # sem data YYMMDD no título, só aceita se mencionar explicitamente SNS/selca/Bubble/Weverse
        return False

    # 2) Valida também data de publicação no feed (<= MAX_SELCA_AGE_DAYS)
    if published_ts:
        age_sec = time.time() - published_ts
        if age_sec > MAX_SELCA_AGE_DAYS * 86400:
            return False

    return True


def _extract_reddit_image(entry):
    """Prioriza link direto `i.redd.it` em alta resolução, depois `media_thumbnail` / `<img>`."""
    raw_html = (entry.get("summary") or entry.get("description") or "")
    m_direct = _DIRECT_IMG_RE.search(raw_html)
    if m_direct:
        url = html.unescape(m_direct.group(1))
        if is_safe_http_url(url):
            return url

    for field in ("media_thumbnail", "media_content"):
        media = entry.get(field)
        if isinstance(media, list) and media:
            url = media[0].get("url")
            if is_safe_http_url(url):
                return url

    m_img = _IMG_SRC_RE.search(raw_html)
    if m_img:
        url = html.unescape(m_img.group(1))
        if is_safe_http_url(url):
            return url
    return ""


def _clean_text(raw, max_len=320):
    if not raw:
        return ""
    txt = html.unescape(_HTML_TAG_RE.sub(" ", str(raw)))
    return re.sub(r"\s+", " ", txt).strip()[:max_len]


def _resolve_subreddits(favorite_groups, muted_set, group_filter=None):
    if group_filter:
        norm = normalize_group_name(group_filter)
        sub = KNOWN_GG_SUBREDDITS.get(norm)
        if sub:
            return [(group_filter.strip(), sub)]
        # tenta usar o próprio nome limpo como subreddit (ex: "IVE", "NMIXX")
        clean_sub = re.sub(r"[^A-Za-z0-9_]", "", group_filter.strip())
        return [(group_filter.strip(), clean_sub)] if clean_sub else []

    pairs = []
    seen_subs = set()
    for g in favorite_groups or []:
        if g.get("paused"):
            continue
        name = g.get("name") or ""
        if is_group_muted(name, muted_set):
            continue
        sub = g.get("subreddit") or KNOWN_GG_SUBREDDITS.get(normalize_group_name(name))
        if sub and sub.lower() not in seen_subs:
            seen_subs.add(sub.lower())
            pairs.append((name, sub))

    if not pairs:
        for name, sub in DEFAULT_RADAR_SUBREDDITS:
            if not is_group_muted(name, muted_set) and sub.lower() not in seen_subs:
                seen_subs.add(sub.lower())
                pairs.append((name, sub))
    return pairs[:8]


def _extract_json_post_image(post):
    """Extrai imagem em alta resolução de um post JSON do Reddit — suporta
    imagem direta (`i.redd.it`), galerias (`media_metadata`) e `preview`."""
    for key in ("url_overridden_by_dest", "url"):
        u = (post.get(key) or "").strip()
        if re.match(r"^https://(?:i\.redd\.it|i\.imgur\.com)/.+\.(?:jpg|jpeg|png|webp)(?:\?.*)?$", u, re.IGNORECASE):
            if is_safe_http_url(u):
                return u

    # Galerias do Reddit (a maioria dos dumps de Instagram/Bubble usa reddit.com/gallery/...)
    media_meta = post.get("media_metadata")
    if isinstance(media_meta, dict):
        order = [
            it.get("media_id")
            for it in ((post.get("gallery_data") or {}).get("items") or [])
            if isinstance(it, dict) and it.get("media_id")
        ]
        keys = order or list(media_meta.keys())
        for mid in keys:
            meta = media_meta.get(mid)
            if not isinstance(meta, dict) or meta.get("status") != "valid":
                continue
            src = meta.get("s") if isinstance(meta.get("s"), dict) else {}
            raw_u = html.unescape(str(src.get("u") or src.get("gif") or "")).strip()
            if raw_u and is_safe_http_url(raw_u):
                return raw_u

    # Fallback: preview.images[0].source.url
    preview = post.get("preview")
    if isinstance(preview, dict):
        imgs = preview.get("images") or []
        if imgs and isinstance(imgs[0], dict):
            raw_u = html.unescape(str(((imgs[0].get("source") or {}).get("url") or ""))).strip()
            if raw_u and is_safe_http_url(raw_u):
                return raw_u
    return ""


def _fetch_subreddit_selcas_json(group_name, subreddit, today_date=None):
    import json as _json

    data = None
    # 1) Se Reddit OAuth estiver configurado, usa oauth.reddit.com (ZERO 403 no Cloud Run!)
    if is_reddit_oauth_enabled():
        data = fetch_reddit_oauth_json(
            f"/r/{subreddit}/new.json",
            params={"limit": 25, "raw_json": 1},
            timeout=TIMEOUT,
        )

    # 2) Fallback sem OAuth
    if data is None:
        url = f"https://www.reddit.com/r/{subreddit}/new.json?limit=25&raw_json=1"
        try:
            raw = fetch_bounded_bytes(url, headers=HEADERS, timeout=TIMEOUT)
        except Exception:
            return None
        if not raw:
            return None
        try:
            data = _json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    children = ((data.get("data") or {}).get("children") or []) if isinstance(data, dict) else []
    out = []
    for child in children:
        post = (child.get("data") or {}) if isinstance(child, dict) else {}
        if post.get("over_18") or post.get("stickied"):
            continue
        title = (post.get("title") or "").strip()
        permalink = post.get("permalink") or ""
        link = f"https://www.reddit.com{permalink}" if permalink else (post.get("url") or "")
        pub_ts = float(post.get("created_utc") or 0.0)

        if not is_fresh_selca_post(title, published_ts=pub_ts, today_date=today_date):
            continue

        snippet = _clean_text(post.get("selftext") or "")
        if should_reject_item(group_name, title, snippet, allow_if_favorite=True):
            continue

        image_url = _extract_json_post_image(post)
        is_bubble = bool(_BUBBLE_OR_FUN_RE.search(title))
        if not image_url and not is_bubble:
            continue

        out.append(
            {
                "id": stable_item_id("selca", link or title),
                "group": group_name,
                "subreddit": subreddit,
                "title": title,
                "snippet": snippet,
                "image_url": image_url,
                "kind": "bubble" if is_bubble else "selca",
                "published_ts": pub_ts or time.time(),
            }
        )
    return out


def _fetch_subreddit_selcas(group_name, subreddit, today_date=None):
    # 1) Tenta JSON oficial do Reddit (extrai galerias multi-foto de Instagram/Bubble!)
    json_items = _fetch_subreddit_selcas_json(group_name, subreddit, today_date=today_date)
    if json_items is not None:
        return json_items

    # 2) Fallback RSS (compatível com proxies/caches/testes)
    url = f"https://www.reddit.com/r/{subreddit}/new/.rss"
    try:
        raw = fetch_bounded_bytes(url, headers=HEADERS, timeout=TIMEOUT)
    except Exception:
        return []
    if not raw:
        return []

    parsed = feedparser.parse(raw)
    out = []
    for entry in (parsed.entries or [])[:20]:
        title = (entry.get("title") or "").strip()
        link = (entry.get("link") or "").strip()
        pub_parsed = entry.get("published_parsed") or entry.get("updated_parsed")
        pub_ts = float(calendar.timegm(pub_parsed)) if pub_parsed else 0.0

        if not is_fresh_selca_post(title, published_ts=pub_ts, today_date=today_date):
            continue

        snippet = _clean_text(entry.get("summary") or "")
        if should_reject_item(group_name, title, snippet, allow_if_favorite=True):
            continue

        image_url = _extract_reddit_image(entry)
        is_bubble = bool(_BUBBLE_OR_FUN_RE.search(title))
        # exige foto para selcas normais; aceita só texto se for tradução de Bubble/Weverse/interação
        if not image_url and not is_bubble:
            continue

        out.append(
            {
                "id": stable_item_id("selca", link or title),
                "group": group_name,
                "subreddit": subreddit,
                "title": title,
                "snippet": snippet,
                "image_url": image_url,
                "kind": "bubble" if is_bubble else "selca",
                "published_ts": pub_ts or time.time(),
            }
        )
    return out


def format_selca_caption(item):
    """Gera uma legenda calorosa, natural e em português pra foto/Bubble (sem
    links de redes sociais)."""
    group = item.get("group") or ""
    title = item.get("title") or ""
    snippet = item.get("snippet") or ""
    kind = item.get("kind") or "selca"

    pub_ts = float(item.get("published_ts") or 0.0)
    t_date = parse_yymmdd_date(title)
    if t_date is not None:
        date_tag = f" ({t_date.strftime('%d/%m')})"
    elif pub_ts > 0:
        date_tag = f" ({datetime.fromtimestamp(pub_ts, tz=timezone(timedelta(hours=-3))).strftime('%d/%m')})"
    else:
        date_tag = ""

    if ai_is_enabled():
        prompt = (
            f'Escreva uma legenda curtinha e gostosa em português do Brasil (2 a 3 linhas no máximo) '
            f'pra mandar junto com esta atualização de {"Bubble/Weverse/interação" if kind == "bubble" else "selca nova"} '
            f'do girl group/solista "{group}".\n'
            f'Título original: "{title}"\n'
            f'Trecho/legenda original: "{snippet}"\n\n'
            "REGRAS:\n"
            "- Traduza o que a idol disse/fez de forma natural e charmosa (sem parecer log de sistema).\n"
            "- NÃO inclua nenhum link nem menção a 'clique aqui' ou 'veja no Instagram/Twitter'.\n"
            "- Use apenas HTML simples do Telegram (<b> e <i>, sem Markdown).\n"
            f"- Comece com {'💬' if kind == 'bubble' else '📸'} <b>{html.escape(group, quote=False)}</b>{date_tag} — ..."
        )
        text = generate_text(
            prompt,
            temperature=0.55,
            system_instruction=get_system_prompt(),
            model_override=LITE_MODEL,
            max_output_tokens=260,
        )
        if text:
            from security import sanitize_telegram_html_strict

            cleaned = sanitize_telegram_html_strict(text, allowed_urls=set())
            if cleaned:
                return cleaned

    icon = "💬" if kind == "bubble" else "📸"
    return f"{icon} <b>{html.escape(group, quote=False)}</b>{date_tag} — {html.escape(title, quote=False)}"


def _parse_iso_ts(iso_str):
    if not iso_str:
        return 0.0
    try:
        cleaned = str(iso_str).strip().replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return 0.0


def _extract_bluesky_image(post):
    """Extrai imagem em alta resolução (`fullsize`) de um post do Bluesky."""
    embed = post.get("embed") if isinstance(post, dict) else None
    if not isinstance(embed, dict):
        return ""
    imgs = embed.get("images")
    if not imgs and isinstance(embed.get("media"), dict):
        imgs = embed["media"].get("images")
    if isinstance(imgs, list) and imgs:
        first = imgs[0] if isinstance(imgs[0], dict) else {}
        for key in ("fullsize", "thumb"):
            u = (first.get(key) or "").strip()
            if u and is_safe_http_url(u):
                return u
    return ""


_NEWS_SPAM_URL_RE = re.compile(
    r"(?:https?://|www\.)|(?:soompi\.com|allkpop\.com|koreaboo\.com|wacoca\.com|pub-x\.com|youtube\.com|youtu\.be|tiktok\.com)",
    re.IGNORECASE,
)
_NEWS_HEADLINE_RE = re.compile(
    r"\b(?:watch:|performances?\s+from|donates?|announces?|article|read\s+more|full\s+video|streaming\s+chart)\b",
    re.IGNORECASE,
)


def _actor_matches_group(handle, display_name, norm_grp):
    """Confirma que a conta Bluesky é realmente do grupo pedido (ex: `ivepics.bsky.social`),
    evitando falsos positivos de substring como `active` ou `live` pra `ive`."""
    if not norm_grp:
        return False
    h_low = (handle or "").lower().split(".")[0]
    if h_low == norm_grp or h_low.startswith(norm_grp):
        return True
    if f"{norm_grp}pics" in h_low or f"{norm_grp}updates" in h_low or f"{norm_grp}bot" in h_low:
        return True
    disp_pat = re.compile(rf"(?<![a-z0-9]){re.escape(norm_grp)}(?![a-z0-9])", re.IGNORECASE)
    if disp_pat.search(display_name or ""):
        return True
    return False


def _fetch_bluesky_selcas(group_name, today_date=None):
    """Descobre dinamicamente contas de fotos/fansite/updates no Bluesky
    (`{grupo}pics`, `{grupo} pics`, `{grupo} updates`) e lê os posts com foto
    via `getAuthorFeed` (API pública oficial `200 OK`, sem chave e sem 403)."""
    import json as _json
    from urllib.parse import quote_plus

    norm_grp = normalize_group_name(group_name or "")
    if not norm_grp:
        return []

    handles = []
    seen_handles = set()
    for q in (f"{norm_grp}pics", f"{group_name} pics", f"{group_name} updates"):
        if len(handles) >= 4:
            break
        search_url = (
            "https://public.api.bsky.app/xrpc/app.bsky.actor.searchActors"
            f"?q={quote_plus(q)}&limit=8"
        )
        try:
            raw_actors = fetch_bounded_bytes(search_url, headers=HEADERS, timeout=TIMEOUT)
        except Exception:
            raw_actors = None
        if not raw_actors:
            continue
        try:
            actors_data = _json.loads(raw_actors.decode("utf-8"))
        except Exception:
            continue
        for actor in (actors_data.get("actors") or []):
            handle = (actor.get("handle") or "").strip()
            disp = (actor.get("displayName") or "").strip()
            if not handle or handle in seen_handles or handle == "handle.invalid":
                continue
            if _actor_matches_group(handle, disp, norm_grp):
                seen_handles.add(handle)
                handles.append(handle)
            if len(handles) >= 4:
                break

    out = []
    seen_uris = set()
    ref_today = today_date if today_date is not None else datetime.now(timezone(timedelta(hours=-3))).date()
    now_ts = time.time()
    max_age_days = max(MAX_SELCA_AGE_DAYS, 10)

    for handle in handles:
        feed_url = (
            "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
            f"?actor={quote_plus(handle)}&limit=15&filter=posts_with_media"
        )
        try:
            raw_feed = fetch_bounded_bytes(feed_url, headers=HEADERS, timeout=TIMEOUT)
        except Exception:
            raw_feed = None
        if not raw_feed:
            continue
        try:
            feed_data = _json.loads(raw_feed.decode("utf-8"))
        except Exception:
            continue

        for entry in (feed_data.get("feed") or []):
            post = entry.get("post") if isinstance(entry, dict) else None
            if not isinstance(post, dict):
                continue
            uri = post.get("uri") or ""
            if not uri or uri in seen_uris:
                continue
            record = post.get("record") if isinstance(post.get("record"), dict) else {}
            text = (record.get("text") or "").strip()
            if _REJECT_POST_RE.search(text) or _NEWS_SPAM_URL_RE.search(text) or _NEWS_HEADLINE_RE.search(text):
                continue

            pub_ts = _parse_iso_ts(record.get("createdAt"))
            if pub_ts and (now_ts - pub_ts) > max_age_days * 86400:
                continue

            title_date = parse_yymmdd_date(text)
            if title_date is not None:
                delta = (ref_today - title_date).days
                if delta > max_age_days or delta < -1:
                    continue

            if text and should_reject_item("", text, ""):
                continue

            image_url = _extract_bluesky_image(post)
            is_bubble = bool(_BUBBLE_OR_FUN_RE.search(text))
            if not image_url and not is_bubble:
                continue

            seen_uris.add(uri)
            clean_title = text[:160] if text else f"{group_name} — foto recente"
            out.append(
                {
                    "id": stable_item_id("selca_bsky", uri),
                    "group": group_name,
                    "subreddit": f"bsky:{handle}",
                    "title": clean_title,
                    "snippet": text[:320],
                    "image_url": image_url,
                    "kind": "bubble" if is_bubble else "selca",
                    "published_ts": pub_ts or now_ts,
                }
            )
            if len(out) >= 4:
                break
        if len(out) >= 4:
            break
    return out


def _fetch_mastodon_selcas(group_name, today_date=None):
    """Fallback público aberto (`mastodon.social` tag timeline com mídia) —
    rejeita estritamente bots de notícias com links externos (`soompi`, `wacoca`,
    `pub-x`, etc.), mantendo apenas fotos genuínas de idols/fansites."""
    import json as _json

    tag = re.sub(r"[^A-Za-z0-9]", "", group_name or "").lower()
    if not tag:
        return []

    url = f"https://mastodon.social/api/v1/timelines/tag/{tag}?only_media=true&limit=20"
    try:
        raw = fetch_bounded_bytes(url, headers=HEADERS, timeout=TIMEOUT)
    except Exception:
        return []
    if not raw:
        return []
    try:
        posts = _json.loads(raw.decode("utf-8"))
    except Exception:
        return []
    if not isinstance(posts, list):
        return []

    out = []
    ref_today = today_date if today_date is not None else datetime.now(timezone(timedelta(hours=-3))).date()
    now_ts = time.time()

    for post in posts:
        if not isinstance(post, dict) or post.get("sensitive"):
            continue
        post_id = str(post.get("id") or "")
        text = _clean_text(post.get("content") or "")
        # bloqueia bots de notícias/agregadores com links externos ou manchetes de artigo
        if not text or _REJECT_POST_RE.search(text) or _NEWS_SPAM_URL_RE.search(text) or _NEWS_HEADLINE_RE.search(text):
            continue

        pub_ts = _parse_iso_ts(post.get("created_at"))
        if pub_ts and (now_ts - pub_ts) > MAX_SELCA_AGE_DAYS * 86400:
            continue

        title_date = parse_yymmdd_date(text)
        if title_date is not None:
            delta = (ref_today - title_date).days
            if delta > MAX_SELCA_AGE_DAYS or delta < -1:
                continue

        if should_reject_item("", text, ""):
            continue

        image_url = ""
        for att in (post.get("media_attachments") or []):
            if isinstance(att, dict) and att.get("type") == "image":
                u = (att.get("url") or att.get("preview_url") or "").strip()
                if u and is_safe_http_url(u):
                    image_url = u
                    break
        if not image_url:
            continue

        is_bubble = bool(_BUBBLE_OR_FUN_RE.search(text))
        out.append(
            {
                "id": stable_item_id("selca_masto", post_id or image_url),
                "group": group_name,
                "subreddit": f"mastodon:#{tag}",
                "title": text[:160],
                "snippet": text[:320],
                "image_url": image_url,
                "kind": "bubble" if is_bubble else "selca",
                "published_ts": pub_ts or now_ts,
            }
        )
        if len(out) >= 4:
            break
    return out


_TG_POST_ID_RE = re.compile(r'data-post="([^"]+)"')
_TG_PHOTO_RE = re.compile(r"tgme_widget_message_photo_wrap[^>]+background-image:url\('([^']+)'\)")
_TG_TIME_RE = re.compile(r'datetime="([^"]+)"')
_TG_TEXT_RE = re.compile(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.DOTALL)


def _fetch_telegram_channel_selcas(group_name, channel_hint=None, today_date=None):
    """Puxa selcas, fotos de fansite, Instagram e traduções de Bubble/Weverse
    diretamente de canais públicos do Telegram (`https://t.me/s/{canal}`) —
    100% gratuito, zero API key, zero 403 em nuvem e fotos em alta resolução."""
    norm_grp = normalize_group_name(group_name or "")
    if not norm_grp and not channel_hint:
        return []

    candidates = []
    if channel_hint:
        candidates.append(re.sub(r"^@", "", str(channel_hint).strip()))
    if norm_grp:
        for suffix in ("updates", "daily", "archive", "pics", "news"):
            handle = f"{norm_grp}{suffix}"
            if handle not in candidates:
                candidates.append(handle)

    ref_today = today_date if today_date is not None else datetime.now(timezone(timedelta(hours=-3))).date()
    now_ts = time.time()
    max_age_days = max(MAX_SELCA_AGE_DAYS, 7)

    out = []
    for handle in candidates:
        url = f"https://t.me/s/{handle}"
        try:
            raw = fetch_bounded_bytes(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=TIMEOUT)
        except Exception:
            raw = None
        if not raw:
            continue
        page = raw.decode("utf-8", errors="ignore")
        blocks = page.split("tgme_widget_message_wrap")
        if len(blocks) <= 1:
            continue

        # mais recentes ficam no final da página do t.me/s/
        for blk in reversed(blocks[1:]):
            m_img = _TG_PHOTO_RE.search(blk)
            m_txt = _TG_TEXT_RE.search(blk)
            text = _clean_text(m_txt.group(1)) if m_txt else ""
            image_url = html.unescape(m_img.group(1)).strip() if m_img else ""

            if image_url and not is_safe_http_url(image_url):
                image_url = ""
            is_bubble = bool(_BUBBLE_OR_FUN_RE.search(text))
            if not image_url and not is_bubble:
                continue

            if text and (_REJECT_POST_RE.search(text) or should_reject_item("", text, "")):
                continue

            m_dt = _TG_TIME_RE.search(blk)
            pub_ts = _parse_iso_ts(m_dt.group(1)) if m_dt else 0.0
            if pub_ts and (now_ts - pub_ts) > max_age_days * 86400:
                continue

            title_date = parse_yymmdd_date(text)
            if title_date is not None:
                delta = (ref_today - title_date).days
                if delta > max_age_days or delta < -1:
                    continue

            m_id = _TG_POST_ID_RE.search(blk)
            post_id = m_id.group(1) if m_id else (image_url or text[:60])
            out.append(
                {
                    "id": stable_item_id("selca_tg", post_id),
                    "group": group_name,
                    "subreddit": f"t.me/{handle}",
                    "title": text[:160] if text else f"{group_name} — foto nova",
                    "snippet": text[:320],
                    "image_url": image_url,
                    "kind": "bubble" if is_bubble else "selca",
                    "published_ts": pub_ts or now_ts,
                }
            )
            if len(out) >= 4:
                break
        if out:
            break
    return out


def fetch_fresh_selcas(
    state=None,
    favorite_groups=None,
    muted_groups=None,
    group_filter=None,
    max_items=3,
    mark_seen=True,
    today_date=None,
):
    """Busca selcas novas e atualizações de Bubble/Weverse/interações via
    Bluesky (`getAuthorFeed`) + Mastodon (tag media) + Reddit (fallback),
    retornando até `max_items` dicts prontos com `caption` em pt-BR e `image_url`."""
    muted_set = build_muted_set(muted_groups)
    targets = _resolve_subreddits(favorite_groups, muted_set, group_filter=group_filter)
    if not targets:
        return []

    seen_map = state.setdefault("selca_seen", {}) if isinstance(state, dict) else {}
    raw_posts = []

    social_groups = [group_filter.strip()] if group_filter else [grp for grp, _ in targets[:3]]
    tg_hints = {
        normalize_group_name(g.get("name") or ""): g.get("telegram_channel")
        for g in (favorite_groups or [])
        if g.get("name") and g.get("telegram_channel")
    }

    explicit_subs = {
        normalize_group_name(g.get("name") or "")
        for g in (favorite_groups or [])
        if g.get("name") and g.get("subreddit")
    }
    reddit_targets = (
        targets[:3]
        if is_reddit_oauth_enabled()
        else [(grp, sub) for grp, sub in targets[:3] if normalize_group_name(grp) in explicit_subs]
    )

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = (
            [
                (
                    "t.me:" + grp,
                    pool.submit(
                        _fetch_telegram_channel_selcas,
                        grp,
                        tg_hints.get(normalize_group_name(grp)),
                        today_date,
                    ),
                )
                for grp in social_groups
            ]
            + [("bsky:" + grp, pool.submit(_fetch_bluesky_selcas, grp, today_date)) for grp in social_groups]
            + [("masto:" + grp, pool.submit(_fetch_mastodon_selcas, grp, today_date)) for grp in social_groups]
            + [("r/" + sub, pool.submit(_fetch_subreddit_selcas, grp, sub, today_date)) for grp, sub in reddit_targets]
        )
        for label, fut in futures:
            try:
                raw_posts.extend(fut.result())
            except Exception as exc:
                print(f"[sns_selcas] erro ao consultar {label}: {safe_error_summary(exc)}")

    # prioriza itens com foto, dando preferência a canais públicos do Telegram e Reddit (OAuth)
    def _source_rank(post):
        sub = str(post.get("subreddit") or "")
        if sub.startswith("t.me/"):
            return 0
        if sub.startswith(("bsky:", "mastodon:")):
            return 2
        return 1

    raw_posts.sort(key=lambda p: (0 if p.get("image_url") else 1, _source_rank(p), -p.get("published_ts", 0)))

    selected = []
    now = time.time()
    for post in raw_posts:
        if mark_seen and post["id"] in seen_map:
            continue
        post["caption"] = format_selca_caption(post)
        selected.append(post)
        if mark_seen and isinstance(state, dict):
            seen_map[post["id"]] = now
        if len(selected) >= max_items:
            break

    if isinstance(state, dict) and mark_seen:
        cutoff = now - SEEN_MAX_AGE_DAYS * 86400
        state["selca_seen"] = {k: ts for k, ts in seen_map.items() if ts >= cutoff}

    return selected
