"""Persiste o que já foi visto (vídeos, lançamentos, notícias, radar, fila da
Edição Diária, estante de álbuns, calendário e histórico recente) em `state/seen.json`.

Modos de persistência:
- Local / GitHub Actions cache (padrão): lê e grava em `state/seen.json`.
- Nuvem compartilhada (opcional — ideal para Cloud Run / Fly.io / Railway + Actions):
  se `STATE_GIST_ID` e `GITHUB_TOKEN` (com escopo `gist`) estiverem definidos,
  sincroniza `seen.json` com um GitHub Gist privado, mantendo o mesmo estado entre
  o servidor HTTP rápido (chat em ~2–4s) e o cron do GitHub Actions (edições 12h/20h).
"""
import json
import os

from security import get_http_session, safe_error_summary

_DEFAULT_STATE_PATH = "state/seen.json"
_GIST_FILENAME = "seen.json"
_GIST_TIMEOUT = (4, 8)


def _gist_config(path):
    """Só ativa Gist sync para o caminho padrão (evita interferir em testes com temp paths)."""
    norm = path.replace("\\", "/").lstrip("./")
    if norm != _DEFAULT_STATE_PATH:
        return None, None
    gist_id = (os.environ.get("STATE_GIST_ID") or "").strip()
    token = (os.environ.get("STATE_GIST_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if gist_id and token:
        return gist_id, token
    return None, None


def _gist_headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "SoraKpopBot/3.0",
    }


def _load_from_gist(gist_id, token):
    url = f"https://api.github.com/gists/{gist_id}"
    try:
        resp = get_http_session().get(url, headers=_gist_headers(token), timeout=_GIST_TIMEOUT)
        if resp.status_code != 200:
            print(f"[state] falha ao ler Gist ({resp.status_code}), usando arquivo local.")
            return None
        files = resp.json().get("files") or {}
        entry = files.get(_GIST_FILENAME)
        if not entry:
            return {}
        content = (entry.get("content") or "").strip()
        if not content:
            return {}
        data = json.loads(content)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        print(f"[state] erro ao ler Gist ({safe_error_summary(exc)}), usando arquivo local.")
        return None


def _save_to_gist(state, gist_id, token):
    url = f"https://api.github.com/gists/{gist_id}"
    payload = {
        "files": {
            _GIST_FILENAME: {
                "content": json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            }
        }
    }
    try:
        resp = get_http_session().patch(
            url,
            headers=_gist_headers(token),
            json=payload,
            timeout=_GIST_TIMEOUT,
        )
        if resp.status_code != 200:
            print(f"[state] falha ao salvar Gist ({resp.status_code}).")
            return False
        return True
    except Exception as exc:
        print(f"[state] erro ao salvar Gist ({safe_error_summary(exc)}).")
        return False


def is_gist_sync_enabled():
    gist_id = (os.environ.get("STATE_GIST_ID") or "").strip()
    token = (os.environ.get("STATE_GIST_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    return bool(gist_id and token)


def load_gist_text(filename):
    """Lê um arquivo texto arbitrário (ex: `groups_bot.yaml`) do Gist privado."""
    gist_id = (os.environ.get("STATE_GIST_ID") or "").strip()
    token = (os.environ.get("STATE_GIST_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if not (gist_id and token):
        return None
    url = f"https://api.github.com/gists/{gist_id}"
    try:
        resp = get_http_session().get(url, headers=_gist_headers(token), timeout=_GIST_TIMEOUT)
        if resp.status_code != 200:
            return None
        files = resp.json().get("files") or {}
        entry = files.get(filename)
        if not entry:
            return ""
        return str(entry.get("content") or "")
    except Exception:
        return None


def save_gist_text(filename, content):
    """Salva/atualiza um arquivo texto (ex: `groups_bot.yaml`) no Gist privado."""
    gist_id = (os.environ.get("STATE_GIST_ID") or "").strip()
    token = (os.environ.get("STATE_GIST_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if not (gist_id and token):
        return False
    url = f"https://api.github.com/gists/{gist_id}"
    payload = {"files": {filename: {"content": content or "{}\n"}}}
    try:
        resp = get_http_session().patch(
            url,
            headers=_gist_headers(token),
            json=payload,
            timeout=_GIST_TIMEOUT,
        )
        return resp.status_code == 200
    except Exception:
        return False


def load_state(path=_DEFAULT_STATE_PATH):
    gist_id, token = _gist_config(path)
    if gist_id and token:
        remote = _load_from_gist(gist_id, token)
        if remote is not None:
            # mantém cópia local atualizada como cache/fallback
            try:
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(remote, f, ensure_ascii=False, indent=2, sort_keys=True)
                    f.write("\n")
            except OSError:
                pass
            return remote

    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        content = f.read().strip()
        if not content:
            return {}
        return json.loads(content)


def save_state(state, path=_DEFAULT_STATE_PATH):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")

    gist_id, token = _gist_config(path)
    if gist_id and token:
        _save_to_gist(state, gist_id, token)
