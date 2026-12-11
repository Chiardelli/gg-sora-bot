"""Manda o Resumo Semanal da Sora no Telegram baseado nos acontecimentos REAIS
dos últimos 7 dias (`state["activity_log"]`), com fallback limpo em HTML caso a
IA esteja desligada.

Pensado pra rodar 1x/semana no workflow .github/workflows/weekly-digest.yml.

Uso:
    python src/weekly_digest.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ai import compose_weekly_edition, is_enabled
from state import load_state, save_state
from telegram_notify import build_message_batches, esc, html_link, send_telegram_message

FRIENDLY_SOURCE_NAMES = {
    "check_youtube": "YouTube",
    "check_itunes": "Lançamentos",
    "check_google_news": "Notícias",
    "check_melon": "Melon",
    "radar_kpop": "Radar GG",
}


def _last_week_entries(state, days=7):
    cutoff = time.time() - days * 86400
    log = state.get("activity_log") or []
    return [entry for entry in log if entry.get("ts", 0) >= cutoff]


def build_digest_fallback(counts, week_entries=None):
    """Fallback estruturado em HTML quando a IA não está disponível."""
    sections = ["🗞️ <b>Sora • Resumo da Semana</b>"]

    if week_entries:
        releases = [e for e in week_entries if e.get("kind") in ("mv", "release")]
        others = [e for e in week_entries if e.get("kind") not in ("mv", "release")]

        if releases:
            lines = []
            for e in releases[:8]:
                brief = esc(e.get("brief") or e.get("text") or "")
                url = e.get("url") or ""
                lines.append(f"• {brief}" + (f" ({html_link('abrir', url)})" if url else ""))
            sections.append("💿 <b>Pra colocar na playlist</b>\n" + "\n".join(lines))

        if others:
            lines = []
            for e in others[:8]:
                brief = esc(e.get("brief") or e.get("text") or "")
                lines.append(f"• {brief}")
            sections.append("✨ <b>O que rolou</b>\n" + "\n".join(lines))

    count_lines = []
    total = 0
    for group_name in sorted(counts or {}):
        by_source = counts[group_name]
        group_total = sum(by_source.values())
        if not group_total:
            continue
        total += group_total
        parts = [
            f"{FRIENDLY_SOURCE_NAMES.get(source, source)}: {n}"
            for source, n in sorted(by_source.items())
            if n
        ]
        count_lines.append(f"• <b>{esc(group_name)}</b> ({group_total}): " + ", ".join(parts))

    if count_lines:
        sections.append(f"📊 <b>Movimento da semana ({total})</b>\n" + "\n".join(count_lines))

    if len(sections) == 1:
        return None
    return "\n\n".join(sections)


def main():
    state = load_state()
    counts = state.get("weekly_counts", {})
    week_entries = _last_week_entries(state)

    digest = None
    if week_entries and is_enabled():
        digest = compose_weekly_edition(week_entries)

    if not digest:
        digest = build_digest_fallback(counts, week_entries)

    if digest:
        for batch in build_message_batches([digest]):
            send_telegram_message(batch, parse_mode="HTML", disable_web_page_preview=True)
    else:
        print("Nenhuma novidade na semana — resumo não enviado.")

    state["weekly_counts"] = {}
    save_state(state)


if __name__ == "__main__":
    main()
