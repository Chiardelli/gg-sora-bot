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
        candidate = line if not current else current + "\n" + line
        if len(candidate) > limit:
            if current:
                chunks.append(current)
            current = line[:limit]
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


def send_telegram_photo(photo_url, caption, parse_mode="HTML", reply_markup=None):
    """Envia uma foto com legenda curta (ex: capa do álbum ou thumbnail de MV).
    Rejeita URLs fora de HTTP(S) público e cai graciosamente pra texto se falhar."""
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
        print(f"[telegram] sendPhoto falhou ({resp.status_code}), caindo pra texto: {redact_secrets(resp.text)}")
    except Exception as exc:
        print(f"[telegram] exceção em sendPhoto, caindo pra texto: {safe_error_summary(exc)}")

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


def format_edition_fallback(items, period="noite", date_label=""):
    """Renderiza uma Edição Diária limpa em HTML mesmo sem IA (ou se a IA falhar)."""
    if period == "almoco":
        greeting = f"☀️ <b>Sora • Edição do Almoço</b>{f' ({esc(date_label)})' if date_label else ''}"
    else:
        greeting = f"🌙 <b>Sora • Edição da Noite</b>{f' ({esc(date_label)})' if date_label else ''}"

    favorites = [it for it in items if it.is_favorite]
    radar = [it for it in items if not it.is_favorite]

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
