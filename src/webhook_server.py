"""Servidor HTTP leve para webhook direto do Telegram (Cloud Run / Fly.io / Railway / Render).

Elimina o cold start de 20–30s do GitHub Actions: responde mensagens, /mood, /album,
/estante, /selcas, /calendario e botões inline em ~2–4 segundos usando exatamente o
mesmo código Python da Sora (zero lógica duplicada).

Endpoints:
- GET  /health   -> 200 {"status": "ok"} (healthcheck da nuvem)
- POST /         -> recebe updates do Telegram (valida X-Telegram-Bot-Api-Secret-Token)
- POST /webhook  -> alias de POST /

Variáveis de ambiente esperadas:
- TELEGRAM_BOT_TOKEN        (obrigatório)
- TELEGRAM_CHAT_ID          (obrigatório)
- TELEGRAM_WEBHOOK_SECRET   (altamente recomendado — o mesmo passado no setWebhook)
- GEMINI_API_KEY            (recomendado)
- YOUTUBE_API_KEY           (opcional)
- SORA_CUSTOM_PROMPT        (opcional — sua persona privada)
- STATE_GIST_ID + STATE_GIST_TOKEN (opcional — sincroniza state.json com o GitHub Actions)
- PORT                      (padrão: 8080)
"""
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ai import reset_circuit_breaker  # noqa: E402
from security import safe_error_summary  # noqa: E402
from state import load_state, save_state  # noqa: E402
from telegram_commands import (  # noqa: E402
    _dispatch_command_with_markup,
    handle_callback_query,
)
from telegram_notify import (  # noqa: E402
    answer_callback_query,
    build_message_batches,
    send_chat_action,
    send_telegram_message,
)

MAX_BODY_BYTES = 256 * 1024  # 256 KB
_STATE_LOCK = threading.Lock()
_SEEN_UPDATES_LOCK = threading.Lock()
_SEEN_UPDATE_IDS = set()
_SEEN_UPDATE_ORDER = deque(maxlen=500)


def _mark_update_seen(update_id):
    """Registra `update_id` antes do processamento. Retorna False se já foi visto
    (ex: retry automático do Telegram quando uma busca agêntica leva >5s), evitando
    respostas duplicadas."""
    if update_id is None:
        return True
    with _SEEN_UPDATES_LOCK:
        if update_id in _SEEN_UPDATE_IDS:
            return False
        if len(_SEEN_UPDATE_ORDER) == _SEEN_UPDATE_ORDER.maxlen:
            oldest = _SEEN_UPDATE_ORDER.popleft()
            _SEEN_UPDATE_IDS.discard(oldest)
        _SEEN_UPDATE_ORDER.append(update_id)
        _SEEN_UPDATE_IDS.add(update_id)
        return True


def _send_reply(reply, markup):
    batches = build_message_batches([reply])
    for i, batch in enumerate(batches):
        send_telegram_message(
            batch,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=markup if i == len(batches) - 1 else None,
        )


def verify_webhook_secret(received_token, expected_secret=None):
    """Valida o header `X-Telegram-Bot-Api-Secret-Token` em tempo constante.
    Se `TELEGRAM_WEBHOOK_SECRET` estiver definido, exige correspondência exata."""
    secret = (
        expected_secret
        if expected_secret is not None
        else (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()
    )
    if not secret:
        return True
    if not received_token:
        return False
    return hmac.compare_digest(str(received_token), str(secret))


def _callback_toast(callback_data):
    """Aviso curto instantâneo exibido no Telegram ao clicar num botão inline."""
    data = (callback_data or "").strip().lower()
    if data.startswith("mood:custom"):
        return "🎨 Me conta a vibe..."
    if data.startswith("mood:"):
        return "🎧 Montando sua seleção..."
    if data.startswith(("album:", "shelf:")):
        return "💿 Preparando Raio-X..."
    if data.startswith("feedback:"):
        return "💖 Anotado!"
    mapping = {
        "action:mood": "🎧 Abrindo moods...",
        "action:coluna": "🎙️ Escrevendo sua coluna...",
        "action:curiosidade": "✨ Buscando curiosidade...",
        "action:buzz": "🔥 Vendo o que tá em alta...",
        "action:selcas": "📸 Buscando selcas novas...",
        "action:album": "💿 Qual álbum vamos ouvir?",
        "action:descobrir": "💎 Garimpando grupos novos...",
    }
    return mapping.get(data, "✨ Deixa comigo...")


def handle_telegram_update(update):
    """Processa um update JSON do Telegram com feedback instantâneo (<150ms)
    e retorna True se uma ação foi executada, False se ignorado."""
    if not isinstance(update, dict):
        return False

    if not _mark_update_seen(update.get("update_id")):
        return False

    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not chat_id:
        print("[webhook_server] TELEGRAM_CHAT_ID não configurado.")
        return False

    # garante que uma falha transitória anterior não trave mensagens interativas no servidor contínuo
    reset_circuit_breaker()

    # 1) Clique em botão inline (callback_query)
    cb = update.get("callback_query")
    if isinstance(cb, dict):
        cb_msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
        cb_chat = cb_msg.get("chat") if isinstance(cb_msg.get("chat"), dict) else {}
        if str(cb_chat.get("id")) != str(chat_id):
            return False
        # feedback imediato no Telegram: para o spinner com aviso e mostra "digitando..."
        answer_callback_query(cb.get("id"), text=_callback_toast(cb.get("data")))
        send_chat_action("typing")
        with _STATE_LOCK:
            state = load_state()
            reply, markup = handle_callback_query(cb.get("data"), state=state)
            if reply:
                _send_reply(reply, markup)
                save_state(state)
        return True

    # 2) Mensagem de texto / comando
    message = update.get("message")
    if not isinstance(message, dict):
        return False

    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    if str(chat.get("id")) != str(chat_id):
        return False

    text = (message.get("text") or "").strip()
    if not text:
        return False

    send_chat_action("typing")
    with _STATE_LOCK:
        state = load_state()
        reply, markup = _dispatch_command_with_markup(text, state=state, allow_free_chat=True)
        if reply is not None:
            _send_reply(reply, markup)
            save_state(state)
            return True
        # comandos que enviam fotos direto (ex: /selcas) retornam None mas atualizam o histórico!
        save_state(state)
    return False


class SoraWebhookHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, status_code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/health", "/healthz"):
            self._send_json(200, {"status": "ok", "service": "sora-webhook"})
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        started = time.monotonic()
        if self.path not in ("/", "/webhook"):
            self._send_json(404, {"error": "not found"})
            return

        received_secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not verify_webhook_secret(received_secret):
            self._send_json(401, {"error": "unauthorized"})
            return

        try:
            content_length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"error": "invalid content-length"})
            return

        if content_length <= 0 or content_length > MAX_BODY_BYTES:
            code = 413 if content_length > MAX_BODY_BYTES else 400
            self._send_json(code, {"error": "invalid body size"})
            return

        raw_body = self.rfile.read(content_length)
        try:
            update = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "invalid json"})
            return

        try:
            handled = handle_telegram_update(update)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            print(f"[webhook_server] POST {self.path} handled={handled} ({elapsed_ms}ms)")
            self._send_json(200, {"ok": True})
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            print(f"[webhook_server] erro ao processar update ({elapsed_ms}ms): {safe_error_summary(exc)}")
            # retorna 200 pro Telegram não ficar reenviando em loop o mesmo update que falhou
            self._send_json(200, {"ok": False})

    def log_message(self, format, *args):
        # suprime log padrão verboso do BaseHTTPRequestHandler
        return


def run_server(host="0.0.0.0", port=None):
    bind_port = int(port if port is not None else os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer((host, bind_port), SoraWebhookHandler)
    print(f"[webhook_server] Sora ouvindo em http://{host}:{bind_port} (GET /health, POST /webhook)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
