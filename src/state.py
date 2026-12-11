"""Persiste o que já foi visto (vídeos, lançamentos, notícias, radar, fila da
Edição Diária e histórico recente) em state/seen.json.

No GitHub Actions, esse arquivo e `config/groups_bot.yaml` são preservados no
cache privado do Actions entre execuções (fora do git).
"""
import json
import os


def load_state(path="state/seen.json"):
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        content = f.read().strip()
        if not content:
            return {}
        return json.loads(content)


def save_state(state, path="state/seen.json"):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
