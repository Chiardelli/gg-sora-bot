"""Carrega grupos favoritos, grupos silenciados (/mute) e configurações gerais
a partir de config/groups.yaml e config/groups_bot.yaml."""
import os

import yaml

from models import normalize_group_name
from state import is_gist_sync_enabled, load_gist_text

CURATED_GROUPS_PATH = "config/groups.yaml"
BOT_GROUPS_PATH = "config/groups_bot.yaml"

DEFAULT_SETTINGS = {
    "radar_enabled": True,
    "include_female_soloists": True,  # girl groups + solistas femininas (IU, Sunmi, Taeyeon, etc.)
    "timezone": "America/Sao_Paulo",
    "edition_hours": [12, 20],  # almoço (12h) e noite (20h) BRT
    "instant_mv_and_releases": True,
    "evening_editorial_enabled": True,  # curiosidade / mini-coluna / raio-x de faixa à noite
    "selcas_enabled": True,  # selcas novas + traduções de Bubble/Weverse com foto direta à noite
    "calendar_reminders_enabled": True,  # agenda automática de comebacks/debuts + lembrete na véspera
    "weekly_mood_checkin_enabled": True,  # pergunta seu mood toda sexta às 17h BRT
    "mood_checkin_weekday": 4,  # 0=seg ... 4=sexta
    "mood_checkin_hour": 17,
}


def _read_yaml(path):
    if path.replace("\\", "/").lstrip("./") == BOT_GROUPS_PATH and is_gist_sync_enabled():
        remote_yaml = load_gist_text("groups_bot.yaml")
        if remote_yaml is not None:
            try:
                parsed = yaml.safe_load(remote_yaml) or {}
                if isinstance(parsed, dict):
                    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(remote_yaml)
                    return parsed
            except Exception:
                pass
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_all_config(path=CURATED_GROUPS_PATH, bot_path=BOT_GROUPS_PATH):
    """Lê os dois arquivos YAML apenas UMA vez e devolve `(groups, muted_groups, settings)`."""
    data = _read_yaml(path)
    bot_data = _read_yaml(bot_path)

    groups = list(data.get("groups", []) or [])
    groups.extend(bot_data.get("groups", []) or [])

    muted = []
    seen = set()
    for src in (data, bot_data):
        for name in src.get("muted_groups", []) or []:
            norm = normalize_group_name(name)
            if norm and norm not in seen:
                seen.add(norm)
                muted.append(name.strip())

    settings = dict(DEFAULT_SETTINGS)
    if isinstance(data.get("settings"), dict):
        settings.update(data["settings"])
    if isinstance(bot_data.get("settings"), dict):
        settings.update(bot_data["settings"])

    return groups, muted, settings


def load_config(path=CURATED_GROUPS_PATH, bot_path=BOT_GROUPS_PATH):
    """Carrega a lista de grupos favoritos (manual + /fav ou /addgroup)."""
    groups, _, _ = load_all_config(path, bot_path)
    return groups


def load_settings(path=CURATED_GROUPS_PATH, bot_path=BOT_GROUPS_PATH):
    """Carrega configurações gerais com defaults seguros."""
    _, _, settings = load_all_config(path, bot_path)
    return settings


def load_muted_groups(path=CURATED_GROUPS_PATH, bot_path=BOT_GROUPS_PATH):
    """Carrega nomes de grupos/solistas silenciados pelo usuário (/mute)."""
    _, muted, _ = load_all_config(path, bot_path)
    return muted


def build_muted_set(muted_groups):
    """Pré-normaliza `muted_groups` em um set pra lookup O(1)."""
    return {normalize_group_name(m) for m in (muted_groups or []) if normalize_group_name(m)}


def is_group_muted(group_name, muted_groups):
    """Verifica se um nome de grupo/solista bate com algum silenciado.
    Aceita lista original ou set já normalizado via `build_muted_set` (O(1))."""
    target = normalize_group_name(group_name)
    if not target or not muted_groups:
        return False
    if isinstance(muted_groups, (set, frozenset)):
        return target in muted_groups
    return any(normalize_group_name(m) == target for m in muted_groups)
