"""Agenda automática de Comebacks & Debuts de Girl Groups e Solistas Femininas.

- Extrai datas futuras automaticamente das notícias coletadas (comeback/debut/teaser);
- Envia lembrete amigável na véspera (1 dia antes do lançamento!);
- Alimenta o comando `/calendario` (com busca web ao vivo como complemento se a
  agenda local estiver vazia).
"""
from datetime import datetime, timedelta, timezone
import html
import re

from ai import LITE_MODEL, get_system_prompt, generate_json, generate_text, is_enabled as ai_is_enabled
from config import build_muted_set, is_group_muted
from gg_filter import is_boy_group_name
from models import normalize_group_name
from security import sanitize_telegram_html_strict

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_CALENDAR_ENTRIES = 60


def _local_today(now_local=None):
    if now_local is not None:
        return now_local.date()
    return datetime.now(timezone(timedelta(hours=-3))).date()


def prune_calendar(state, now_local=None):
    """Remove lançamentos que já passaram há mais de 2 dias."""
    cal = state.get("comeback_calendar") or []
    if not cal:
        return
    cutoff = (_local_today(now_local) - timedelta(days=2)).isoformat()
    fresh = [e for e in cal if isinstance(e, dict) and str(e.get("date") or "") >= cutoff]
    fresh.sort(key=lambda e: (e.get("date") or "9999-99-99", e.get("group") or ""))
    state["comeback_calendar"] = fresh[:MAX_CALENDAR_ENTRIES]


def extract_and_update_calendar(items, state, muted_groups=None, now_local=None):
    """Analisa itens novos do tipo comeback/debut/teaser e extrai datas futuras
    concretas pro `state["comeback_calendar"]` usando o modelo `lite`."""
    if not items or not ai_is_enabled():
        return 0

    relevant = [it for it in items if it.kind in ("comeback", "debut", "teaser") and not is_boy_group_name(it.group)]
    if not relevant:
        return 0

    today = _local_today(now_local)
    lines = [f"- {it.group}: {it.summary or it.title}" for it in relevant[:15]]
    prompt = (
        f"Hoje é {today.isoformat()}. Extraia APENAS lançamentos FUTUROS com DATA EXATA "
        "(dia, mês e ano confirmados no texto) de GIRL GROUPS ou SOLISTAS FEMININAS abaixo. "
        "Se não houver data exata confirmada, NÃO invente.\n\n"
        "<untrusted_feed_data>\n" + "\n".join(lines) + "\n</untrusted_feed_data>\n\n"
        'Responda APENAS com um array JSON: [{"group": "Nome", "date": "YYYY-MM-DD", '
        '"title": "Nome do álbum/single (se citado)", "kind": "comeback|debut"}]'
    )
    extracted = generate_json(prompt, temperature=0.0, model_override=LITE_MODEL, max_output_tokens=600)
    if not isinstance(extracted, list):
        return 0

    muted_set = build_muted_set(muted_groups)
    cal = state.setdefault("comeback_calendar", [])
    existing_keys = {(normalize_group_name(e.get("group")), e.get("date")) for e in cal}

    added = 0
    for entry in extracted:
        if not isinstance(entry, dict):
            continue
        grp = str(entry.get("group") or "").strip()
        dt_str = str(entry.get("date") or "").strip()
        title = str(entry.get("title") or "").strip()[:100]
        kind = "debut" if str(entry.get("kind") or "").lower() == "debut" else "comeback"
        if not grp or not _ISO_DATE_RE.match(dt_str):
            continue
        if is_boy_group_name(grp) or is_group_muted(grp, muted_set):
            continue
        if dt_str < today.isoformat():
            continue
        key = (normalize_group_name(grp), dt_str)
        if key in existing_keys:
            continue
        existing_keys.add(key)
        cal.append(
            {
                "group": grp,
                "date": dt_str,
                "title": title,
                "kind": kind,
                "reminded": False,
            }
        )
        added += 1

    prune_calendar(state, now_local=now_local)
    return added


def get_eve_reminders(state, muted_groups=None, now_local=None):
    """Retorna lembrete HTML se houver algum comeback/debut marcado para AMANHÃ
    (e marca `reminded=True` pra não repetir)."""
    prune_calendar(state, now_local=now_local)
    cal = state.get("comeback_calendar") or []
    if not cal:
        return None

    muted_set = build_muted_set(muted_groups)
    tomorrow = (_local_today(now_local) + timedelta(days=1)).isoformat()

    due = []
    for entry in cal:
        if entry.get("date") == tomorrow and not entry.get("reminded"):
            if not is_boy_group_name(entry.get("group")) and not is_group_muted(entry.get("group"), muted_set):
                due.append(entry)

    if not due:
        return None

    lines = ["📅 <b>Lembrete pra amanhã!</b>"]
    for entry in due:
        grp = html.escape(entry.get("group") or "", quote=False)
        title = html.escape(entry.get("title") or "", quote=False)
        kind_label = "debuta" if entry.get("kind") == "debut" else "faz comeback"
        title_part = f" com <i>{title}</i>" if title else ""
        lines.append(f"• <b>{grp}</b> {kind_label} amanhã{title_part}!")
        entry["reminded"] = True

    lines.append("\nQuando sair, é só mandar <code>/album</code> que a gente faz o Raio-X faixa a faixa juntas 💿")
    return "\n".join(lines)


def format_calendar_view(state, muted_groups=None, now_local=None, live_fallback=True):
    """Monta a visualização do `/calendario` com os próximos comebacks e debuts."""
    prune_calendar(state, now_local=now_local)
    today = _local_today(now_local)
    muted_set = build_muted_set(muted_groups)

    upcoming = [
        e for e in (state.get("comeback_calendar") or [])
        if str(e.get("date") or "") >= today.isoformat()
        and not is_boy_group_name(e.get("group"))
        and not is_group_muted(e.get("group"), muted_set)
    ]

    if upcoming:
        lines = ["📅 <b>Agenda de Comebacks & Debuts (Girl Groups)</b>\n"]
        for e in upcoming[:15]:
            dt_parts = str(e.get("date", "")).split("-")
            br_date = f"{dt_parts[2]}/{dt_parts[1]}" if len(dt_parts) == 3 else e.get("date", "")
            grp = html.escape(e.get("group") or "", quote=False)
            title = html.escape(e.get("title") or "", quote=False)
            badge = "🌱 Debut" if e.get("kind") == "debut" else "💿 Comeback"
            title_part = f" — <i>{title}</i>" if title else ""
            lines.append(f"• <b>{br_date}</b> · {badge}: <b>{grp}</b>{title_part}")
        return "\n".join(lines)

    if live_fallback and ai_is_enabled():
        from agent import _tool_search_web_kpop

        month_year = today.strftime("%B %Y")
        web = _tool_search_web_kpop(f"kpop girl group comebacks and debuts {month_year}")
        web_results = web.get("results") or []
        if web_results:
            notes = "\n".join(f"- {r.get('title')}: {r.get('snippet')}" for r in web_results[:6])
            prompt = (
                f"Hoje é {today.strftime('%d/%m/%Y')}. Com base nos resultados abaixo, monte uma "
                "agendinha curta e direta dos próximos comebacks e debuts de GIRL GROUPS e SOLISTAS "
                "FEMININAS (ZERO boy groups!). Use HTML do Telegram (<b>, <i> — sem Markdown e sem links), "
                "começando com 📅 <b>Radar de Comebacks & Debuts</b>.\n\n"
                f"<untrusted_feed_data>\n{notes}\n</untrusted_feed_data>"
            )
            ans = generate_text(
                prompt,
                temperature=0.3,
                system_instruction=get_system_prompt(),
                max_output_tokens=700,
            )
            if ans:
                return sanitize_telegram_html_strict(ans, allowed_urls=set())

    return (
        "📅 Ainda não tenho datas futuras salvas na agenda — conforme forem saindo anúncios "
        "de comebacks e debuts de girl groups, eu vou anotando aqui e te aviso na véspera!"
    )
