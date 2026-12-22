"""Simulador interativo da Sora no terminal (sem precisar do Telegram!).

Permite conversar com a Sora, testar /mood, /playlist, /album, /faixa, /coluna,
/curiosidade, /buzz, /descobrir e até "clicar" nos botões inline digitando o
número do botão — usando sua GEMINI_API_KEY (do ambiente ou de um arquivo .env).

Uso:
    python src/cli_chat.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ai import reset_circuit_breaker
from telegram_commands import _dispatch_command_with_markup, handle_callback_query
from telegram_notify import strip_html


def _load_dotenv_if_present(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


def _flatten_buttons(markup):
    if not isinstance(markup, dict):
        return []
    buttons = []
    for row in markup.get("inline_keyboard") or []:
        for btn in row:
            if isinstance(btn, dict) and btn.get("callback_data"):
                buttons.append((btn.get("text", ""), btn["callback_data"]))
    return buttons


def _print_sora_reply(reply_html, markup):
    print("\n" + "─" * 60)
    print(strip_html(reply_html))
    buttons = _flatten_buttons(markup)
    if buttons:
        print("\nBotões (digite o número pra clicar):")
        for idx, (label, _) in enumerate(buttons, 1):
            print(f"  [{idx}] {label}")
    print("─" * 60 + "\n")
    return buttons


def main():
    _load_dotenv_if_present()
    if not os.environ.get("GEMINI_API_KEY"):
        print("⚠️  GEMINI_API_KEY não encontrada no ambiente nem no .env.")
        print('   Defina no PowerShell antes de rodar: $env:GEMINI_API_KEY="SUA_CHAVE"\n')

    print("🌸 Sora — Modo Terminal Interativo")
    print("   Teste /help, /mood, /album REBOOT - Wonder Girls, /coluna, /curiosidade, /buzz")
    print("   Ou converse normalmente! Digite 'sair' para encerrar.\n")

    state = {}
    last_buttons = []

    while True:
        try:
            user_input = input("Você > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nAté logo! 🌸")
            break

        if not user_input:
            continue
        if user_input.lower() in ("sair", "exit", "quit"):
            print("Até logo! 🌸")
            break

        # no chat interativo, reseta o circuit breaker a cada nova mensagem da usuária
        reset_circuit_breaker()

        # se digitou um número correspondente a um botão da última resposta, simula o clique!
        if user_input.isdigit() and last_buttons:
            idx = int(user_input) - 1
            if 0 <= idx < len(last_buttons):
                label, cb_data = last_buttons[idx]
                print(f"[clicou em: {label}]")
                reply, markup = handle_callback_query(cb_data, state=state)
                if reply:
                    last_buttons = _print_sora_reply(reply, markup)
                continue

        def _log_tool(fn_name, fn_args):
            summary_arg = next(iter(fn_args.values()), "") if isinstance(fn_args, dict) else ""
            print(f"  🔎 [Sora consultou {fn_name}({summary_arg!r})]")

        reply, markup = _dispatch_command_with_markup(
            user_input,
            state=state,
            allow_free_chat=True,
            on_tool_call=_log_tool,
        )
        if reply:
            last_buttons = _print_sora_reply(reply, markup)
        else:
            print("(comando não reconhecido — tente /help)\n")


if __name__ == "__main__":
    main()
