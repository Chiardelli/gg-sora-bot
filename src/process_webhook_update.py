"""Processa um único update do Telegram recebido via repository_dispatch,
disparado pelo Cloudflare Worker (veja cloudflare-worker/) assim que o
Telegram entrega a mensagem — resposta em segundos, sem esperar o cron.

Também aceita conversa natural no chat (sem precisar digitar /ask) com rate
limiting e sem registrar conteúdo de mensagens privadas em logs públicos.

Uso (rodado pelo workflow .github/workflows/telegram-webhook.yml):
    TELEGRAM_UPDATE_JSON='{...}' python src/process_webhook_update.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from state import load_state, save_state  # noqa: E402
from telegram_commands import _dispatch_command  # noqa: E402
from telegram_notify import build_message_batches, send_telegram_message  # noqa: E402


def main():
    raw = os.environ.get("TELEGRAM_UPDATE_JSON", "").strip()
    if not raw:
        print("[process_webhook_update] TELEGRAM_UPDATE_JSON vazio, nada a fazer.")
        return

    try:
        update = json.loads(raw)
    except json.JSONDecodeError:
        print("[process_webhook_update] TELEGRAM_UPDATE_JSON inválido (JSON malformado).")
        return

    if not isinstance(update, dict):
        print("[process_webhook_update] TELEGRAM_UPDATE_JSON com estrutura inesperada.")
        return

    message = update.get("message")
    if not isinstance(message, dict):
        return

    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    if not chat_id or str(chat.get("id")) != str(chat_id):
        print("[process_webhook_update] update de outro chat, ignorado.")
        return

    state = load_state()
    text = (message.get("text") or "").strip()
    reply = _dispatch_command(text, state=state, allow_free_chat=True)
    if reply is not None:
        for batch in build_message_batches([reply]):
            send_telegram_message(batch, parse_mode="HTML", disable_web_page_preview=True)
        save_state(state)
    else:
        print(f"[process_webhook_update] mensagem ignorada (len={len(text)}).")


if __name__ == "__main__":
    main()
