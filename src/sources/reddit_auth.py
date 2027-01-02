"""Autenticação OAuth2 oficial gratuita do Reddit (`grant_type=client_credentials`),
sem precisar de senha de usuário — apenas `REDDIT_CLIENT_ID` e `REDDIT_CLIENT_SECRET`.

Desbloqueia `https://oauth.reddit.com/r/{sub}/new.json` com até 100 req/min
sem erro `403` em Google Cloud Run e GitHub Actions.
"""
import os
import threading
import time

from security import get_http_session, safe_error_summary

REDDIT_USER_AGENT = "python:sora-kpop-bot:v3.2 (by /u/sora_gg_bot)"
_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE = {"token": "", "expires_at": 0.0}


def is_reddit_oauth_enabled():
    return bool(
        (os.environ.get("REDDIT_CLIENT_ID") or "").strip()
        and (os.environ.get("REDDIT_CLIENT_SECRET") or "").strip()
    )


def get_reddit_access_token():
    """Obtém (e faz cache em memória até expirar) um Bearer token via `client_credentials`."""
    client_id = (os.environ.get("REDDIT_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("REDDIT_CLIENT_SECRET") or "").strip()
    if not (client_id and client_secret):
        return None

    now = time.time()
    with _TOKEN_LOCK:
        if _TOKEN_CACHE["token"] and now < _TOKEN_CACHE["expires_at"] - 60:
            return _TOKEN_CACHE["token"]

        try:
            resp = get_http_session().post(
                "https://www.reddit.com/api/v1/access_token",
                auth=(client_id, client_secret),
                data={"grant_type": "client_credentials"},
                headers={"User-Agent": REDDIT_USER_AGENT},
                timeout=(5, 10),
            )
            resp.raise_for_status()
            data = resp.json()
            token = (data.get("access_token") or "").strip()
            expires_in = float(data.get("expires_in") or 3600)
            if token:
                _TOKEN_CACHE["token"] = token
                _TOKEN_CACHE["expires_at"] = now + expires_in
                return token
        except Exception as exc:
            print(f"[reddit_auth] falha ao obter token OAuth: {safe_error_summary(exc)}")
            return None
    return None


def fetch_reddit_oauth_json(path, params=None, timeout=(5, 10)):
    """Faz GET autenticado em `https://oauth.reddit.com{path}` e retorna o JSON (dict) ou None."""
    token = get_reddit_access_token()
    if not token:
        return None
    clean_path = path if path.startswith("/") else f"/{path}"
    url = f"https://oauth.reddit.com{clean_path}"
    try:
        resp = get_http_session().get(
            url,
            params=params or {},
            headers={
                "Authorization": f"Bearer {token}",
                "User-Agent": REDDIT_USER_AGENT,
            },
            timeout=timeout,
        )
        if resp.status_code == 401:
            # token expirou antes do previsto: invalida cache
            with _TOKEN_LOCK:
                _TOKEN_CACHE["token"] = ""
                _TOKEN_CACHE["expires_at"] = 0.0
            return None
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        print(f"[reddit_auth] erro em GET {clean_path}: {safe_error_summary(exc)}")
        return None
