"""Utilitários centrais de segurança da Sora:
- `redact_secrets` / `safe_error_summary`: evita vazamento de tokens/API keys
  em logs públicos do GitHub Actions e alertas do Telegram;
- `is_safe_http_url`: valida esquema HTTP(S) e bloqueia hosts locais/IPs privados;
- `fetch_bounded_bytes`: baixa feeds externos com teto de bytes (anti-DoS);
- `sanitize_group_name`: valida nomes de grupo recebidos via comandos;
- `sanitize_telegram_html_strict`: allowlist estrita de tags HTML do Telegram
  (`<b>`, `<i>`, `<code>`, `<a href>`) com bloqueio de links extras injetados
  via prompt injection.
"""
from html.parser import HTMLParser
import html
import ipaddress
import os
import re
import threading
import time
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB
DEFAULT_MAX_GROUP_NAME_LEN = 80
DEFAULT_HTTP_TIMEOUT = (5, 10)  # (connect, read) em segundos

_http_session = None
_http_session_lock = threading.Lock()


def get_http_session():
    """Retorna um `requests.Session` compartilhado (thread-safe na inicialização)
    com connection pooling e HTTP keep-alive."""
    global _http_session
    if _http_session is None:
        with _http_session_lock:
            if _http_session is None:
                session = requests.Session()
                adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10)
                session.mount("https://", adapter)
                session.mount("http://", adapter)
                _http_session = session
    return _http_session

_SECRET_ENV_VARS = ("TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY", "YOUTUBE_API_KEY")
_TELEGRAM_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_QUERY_SECRET_RE = re.compile(r"([?&](?:key|api_key|apikey|token|secret)=)[^&\s\"'<>]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "metadata.google.internal"}
_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost")


def redact_secrets(text):
    """Remove tokens do Telegram, API keys em query strings e valores de
    variáveis de ambiente sensíveis antes de qualquer log ou alerta."""
    if text is None:
        return ""
    s = str(text)
    for var in _SECRET_ENV_VARS:
        val = os.environ.get(var)
        if val and len(val) >= 6:
            s = s.replace(val, "[REDACTED]")
    s = _TELEGRAM_TOKEN_RE.sub("bot[REDACTED]", s)
    s = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", s)
    s = _BEARER_RE.sub(r"\1[REDACTED]", s)
    return s


def safe_error_summary(exc, max_len=180):
    """Formata um resumo curto e seguro de uma exceção sem expor URLs com
    credenciais nem payloads extensos."""
    if exc is None:
        return ""
    name = type(exc).__name__
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    if status is None and hasattr(exc, "resp"):
        status = getattr(exc.resp, "status", None)
    if status is not None:
        return f"{name}(status={status})"
    msg = redact_secrets(str(exc)).replace("\n", " ").strip()
    if len(msg) > max_len:
        msg = msg[: max_len - 1].rstrip() + "…"
    return f"{name}: {msg}" if msg else name


def is_safe_http_url(url, https_only=False):
    """Valida se `url` é HTTP(S) público válido — rejeita `javascript:`, `tg:`,
    `file:`, `data:`, `localhost`, domínios internos e IPs privados/link-local."""
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned) or _CONTROL_CHARS_RE.search(cleaned):
        return False

    try:
        parsed = urlparse(cleaned)
    except Exception:
        return False

    allowed_schemes = ("https",) if https_only else ("https", "http")
    if parsed.scheme.lower() not in allowed_schemes:
        return False

    host = (parsed.hostname or "").strip().lower()
    if not host or host in _BLOCKED_HOSTNAMES or any(host.endswith(suf) for suf in _BLOCKED_SUFFIXES):
        return False

    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    except ValueError:
        # hostname DNS normal: precisa ter pelo menos um ponto (evita nomes internos curtos)
        if "." not in host:
            return False

    return True


def fetch_bounded_bytes(
    url,
    headers=None,
    timeout=DEFAULT_HTTP_TIMEOUT,
    max_bytes=DEFAULT_MAX_RESPONSE_BYTES,
    http_cache=None,
):
    """Faz GET via Session compartilhada (`stream=True`), valida URL inicial e
    final (pós-redirect), suporta revalidação condicional (`ETag` /
    `If-Modified-Since` -> retorna `None` em `304 Not Modified`) e limita o
    total de bytes lidos em memória."""
    if not is_safe_http_url(url):
        raise ValueError("URL de origem bloqueada pela política de segurança")

    req_headers = dict(headers or {})
    cached_meta = http_cache.get(url) if isinstance(http_cache, dict) else None
    if isinstance(cached_meta, dict):
        if cached_meta.get("etag"):
            req_headers["If-None-Match"] = cached_meta["etag"]
        if cached_meta.get("last_modified"):
            req_headers["If-Modified-Since"] = cached_meta["last_modified"]

    resp = get_http_session().get(url, headers=req_headers, timeout=timeout, stream=True)
    try:
        if getattr(resp, "status_code", None) == 304:
            if isinstance(cached_meta, dict):
                cached_meta["ts"] = time.time()
            return None

        resp.raise_for_status()
        final_url = getattr(resp, "url", None)
        if isinstance(final_url, str) and final_url and not is_safe_http_url(final_url):
            raise ValueError("Redirecionamento para URL não permitida")

        resp_headers = getattr(resp, "headers", None) or {}
        content_len = resp_headers.get("Content-Length")
        if content_len and str(content_len).isdigit() and int(content_len) > max_bytes:
            raise ValueError(f"Resposta excede limite de {max_bytes} bytes")

        # suporte a mocks em testes que definem apenas `.content` sem `iter_content`
        iter_fn = getattr(resp, "iter_content", None)
        if callable(iter_fn):
            chunks = []
            total = 0
            for chunk in iter_fn(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Resposta excede limite de {max_bytes} bytes")
                chunks.append(chunk)
            if chunks:
                raw = b"".join(chunks)
            else:
                raw = getattr(resp, "content", b"") or b""
                if len(raw) > max_bytes:
                    raise ValueError(f"Resposta excede limite de {max_bytes} bytes")
        else:
            raw = getattr(resp, "content", b"") or b""
            if len(raw) > max_bytes:
                raise ValueError(f"Resposta excede limite de {max_bytes} bytes")

        if isinstance(http_cache, dict):
            etag = resp_headers.get("ETag")
            last_mod = resp_headers.get("Last-Modified")
            if etag or last_mod:
                http_cache[url] = {
                    "etag": etag or "",
                    "last_modified": last_mod or "",
                    "ts": time.time(),
                }
        return raw
    finally:
        close_fn = getattr(resp, "close", None)
        if callable(close_fn):
            close_fn()


def sanitize_group_name(name, max_len=DEFAULT_MAX_GROUP_NAME_LEN):
    """Normaliza e valida nome de grupo recebido via comando do Telegram."""
    if not name or not isinstance(name, str):
        return None
    cleaned = _CONTROL_CHARS_RE.sub(" ", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or len(cleaned) > max_len:
        return None
    return cleaned


class _TelegramHTMLSanitizer(HTMLParser):
    """Allowlist estrita para HTML do Telegram: permite apenas `<b>`, `<i>`,
    `<code>` e `<a href="...">` (com URL segura e dentro de `allowed_urls`
    quando informado). Qualquer outra tag ou link extra injetado é neutralizado."""

    _SIMPLE_TAGS = {"b", "i", "code"}

    def __init__(self, allowed_urls=None):
        super().__init__(convert_charrefs=False)
        self.allowed_urls = set(allowed_urls) if allowed_urls is not None else None
        self.out = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in ("strong",):
            t = "b"
        elif t in ("em",):
            t = "i"

        if t in self._SIMPLE_TAGS:
            self.out.append(f"<{t}>")
            self.stack.append(t)
        elif t == "a":
            href = ""
            for k, v in attrs:
                if k.lower() == "href" and v:
                    href = html.unescape(v.strip())
                    break
            url_ok = is_safe_http_url(href) and (
                self.allowed_urls is None or href in self.allowed_urls
            )
            if url_ok:
                safe_href = html.escape(href, quote=True)
                self.out.append(f'<a href="{safe_href}">')
                self.stack.append("a")
            else:
                # mantém texto interno mas descarta o link injetado/inseguro
                self.stack.append(None)

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("strong",):
            t = "b"
        elif t in ("em",):
            t = "i"

        if t not in self._SIMPLE_TAGS and t != "a":
            return

        # fecha a tag correspondente mais recente na pilha (ignora tags descartadas)
        for idx in range(len(self.stack) - 1, -1, -1):
            open_tag = self.stack[idx]
            if open_tag == t or (t == "a" and open_tag is None):
                # fecha quaisquer tags internas abertas antes dela
                while len(self.stack) - 1 > idx:
                    inner = self.stack.pop()
                    if inner:
                        self.out.append(f"</{inner}>")
                popped = self.stack.pop()
                if popped:
                    self.out.append(f"</{popped}>")
                return

    def handle_data(self, data):
        self.out.append(html.escape(data, quote=False))

    def handle_entityref(self, name):
        if name in ("amp", "lt", "gt", "quot", "apos"):
            self.out.append(f"&{name};")
        else:
            # evita corromper "R&B" em "R&B;" quando HTMLParser lê "&B"
            self.out.append(f"&amp;{name}")

    def handle_charref(self, name):
        self.out.append(f"&#{name};")

    def get_html(self):
        while self.stack:
            inner = self.stack.pop()
            if inner:
                self.out.append(f"</{inner}>")
        return "".join(self.out)


_VALID_ALLOWED_TAG_RE = re.compile(
    r"</?(?:b|i|code|strong|em)(?:\s*)>|<a\s+[^>]*>|</a>",
    re.IGNORECASE,
)


def _escape_stray_angle_brackets(text):
    """Escapa `<` que não pertencem a tags HTML permitidas (ex: kaomojis `(^_<)〜☆`,
    `(>_<)`, `<3` ou comparações), impedindo o HTMLParser de truncar/engolir caracteres."""
    parts = []
    last = 0
    for m in _VALID_ALLOWED_TAG_RE.finditer(text):
        chunk = text[last : m.start()]
        parts.append(chunk.replace("<", "&lt;"))
        parts.append(m.group(0))
        last = m.end()
    parts.append(text[last:].replace("<", "&lt;"))
    return "".join(parts)


def sanitize_telegram_html_strict(text, allowed_urls=None):
    """Sanitiza texto pra HTML seguro do Telegram:
    - remove cercas ```html;
    - converte **negrito** acidental pra <b>;
    - preserva kaomojis/símbolos com `<` (ex: `(^_<)〜☆`, `<3`) sem truncar;
    - aplica allowlist estrita de tags (`<b>`, `<i>`, `<code>`, `<a href>`);
    - se `allowed_urls` for fornecido (mesmo vazio `set()`), bloqueia qualquer
      `<a href>` que não esteja nessa lista branca (defesa contra prompt injection).
    """
    if not text:
        return ""
    cleaned = re.sub(r"^```(?:html)?\s*", "", str(text).strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", cleaned)
    cleaned = _escape_stray_angle_brackets(cleaned)

    parser = _TelegramHTMLSanitizer(allowed_urls=allowed_urls)
    parser.feed(cleaned)
    parser.close()
    return parser.get_html().strip()
