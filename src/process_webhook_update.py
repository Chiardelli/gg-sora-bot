"""Processa um único update do Telegram recebido via repository_dispatch,
disparado pelo Cloudflare Worker (veja cloudflare-worker/).

Suporta:
- mensagens normais (conversa contínua com memória da Sora);
- comandos (/mood, /playlist, /coluna, /curiosidade, /buzz, /descobrir, /mute, /fav...);
- cliques em botões inline (`callback_query`, ex: seleção de mood e ações rápidas).

Uso (rodado pelo workflow .github/workflows/telegram-webhook.yml):
    TELEGRAM_UPDATE_JSON='{...}' python src/process_webhook_update.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from state import load_state, save_state  # noqa: E402
from telegram_commands import (  # noqa: E402
    _dispatch_command_with_markup,
    handle_callback_query,
)
from telegram_notify import (  # noqa: E402
    answer_callback_query,
    build_message_batches,
    send_telegram_message,
)


def _send_reply(reply, markup):
    batches = build_message_batches([reply])
    for i, batch in enumerate(batches):
        send_telegram_message(
            batch,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=markup if i == len(batches) - 1 else None,
        )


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

    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not chat_id:
        print("[process_webhook_update] TELEGRAM_CHAT_ID não configurado.")
        return

    # 1) Clique em botão inline (callback_query)
    cb = update.get("callback_query")
    if isinstance(cb, dict):
        cb_msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
        cb_chat = cb_msg.get("chat") if isinstance(cb_msg.get("chat"), dict) else {}
        if str(cb_chat.get("id")) != str(chat_id):
            print("[process_webhook_update] callback de outro chat, ignorado.")
            return
        answer_callback_query(cb.get("id"))
        state = load_state()
        reply, markup = handle_callback_query(cb.get("data"), state=state)
        if reply:
            _send_reply(reply, markup)
            save_state(state)
        return

    # 2) Mensagem de texto / comando
    message = update.get("message")
    if not isinstance(message, dict):
        return

    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    if str(chat.get("id")) != str(chat_id):
        print("[process_webhook_update] update de outro chat, ignorado.")
        return

    state = load_state()
    text = (message.get("text") or "").strip()
    reply, markup = _dispatch_command_with_markup(text, state=state, allow_free_chat=True)
    if reply is not None:
        _send_reply(reply, markup)
        save_state(state)
    else:
        print(f"[process_webhook_update] mensagem ignorada (len={len(text)}).")


if __name__ == "__main__":
    main()
