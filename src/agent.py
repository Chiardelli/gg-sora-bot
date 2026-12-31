"""Camada agêntica da Sora com Function Calling nativo do Gemini.

Em vez de ficar presa em prompts engessados ou listas fixas de grupos, a Sora
decide autonomamente quando precisa consultar ferramentas reais:
- `search_music_catalog`: busca álbuns, músicas e tracklists exatas no iTunes/Apple Music
  (ótimo pra grupos nugu da 2ª/3ª geração e debuts novíssimos sem chutar faixas!);
- `search_wikipedia_kpop`: busca história, discografia e créditos de produção na Wikipedia;
- `search_recent_gg_news`: busca novidades recentes no Radar local + Google News;
- `remember_taste`: salva descobertas sobre o gosto da usuária no perfil;
- `manage_group_list`: favorita ou silencia grupos quando ela pedir em conversa normal.

Economia de tokens:
- Conversas que não precisam de ferramenta terminam em 1 única chamada;
- Teto rígido de 3 passos de ferramenta por turno (`MAX_TOOL_STEPS = 2`);
- Retornos de ferramenta sempre compactos e filtrados por `gg_filter` (zero boy groups).
"""
from datetime import datetime, timedelta, timezone
import html
import re
from urllib.parse import quote, quote_plus

import feedparser

from ai import (
    DEFAULT_MODEL,
    FALLBACK_MODELS,
    GEMINI_API_BASE,
    MAX_ATTEMPTS,
    RETRY_BASE_SECONDS,
    get_system_prompt,
    TIMEOUT,
    is_enabled,
)
from gg_filter import is_boy_group_name, should_reject_item
from security import (
    fetch_bounded_bytes,
    get_http_session,
    is_safe_http_url,
    safe_error_summary,
    sanitize_group_name,
    sanitize_telegram_html_strict,
)

MAX_TOOL_STEPS = 2

TOOL_DECLARATIONS = [
    {
        "name": "search_music_catalog",
        "description": (
            "Busca álbuns, músicas ou a tracklist exata de um álbum de girl group ou solista "
            "feminina no catálogo Apple Music/iTunes (excelente para grupos nugu antigos, "
            "b-sides menos conhecidas e debuts novíssimos). Use entity='album' para achar álbuns "
            "e seus collection_id, entity='tracklist' passando o collection_id no query para obter "
            "a lista exata de faixas na ordem, ou entity='song' para buscar músicas."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": "Nome do grupo/álbum/música ou o collection_id numérico quando entity='tracklist'.",
                },
                "entity": {
                    "type": "STRING",
                    "description": "Tipo de busca: 'album', 'song' ou 'tracklist'.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_wikipedia_kpop",
        "description": (
            "Pesquisa na Wikipedia em inglês informações factuais sobre girl groups (inclusive "
            "nugus de 2ª/3ª geração e debuts recentes), integrantes, história de álbuns, "
            "produtores e compositores."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": "Termo de busca (ex: 'Spica South Korean group', 'GWSN discography', 'Time for the Moon Night GFriend').",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_web_kpop",
        "description": (
            "Pesquisa na web em tempo real (Google Search) sobre girl groups e solistas femininas "
            "de K-pop — ideal para perguntas abertas como 'quais girl groups debutaram recentemente', "
            "'quem produziu tal música', 'comebacks do mês' ou 'o que está em alta'."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": "Pergunta objetiva em inglês ou português para pesquisar na web.",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_recent_gg_news",
        "description": (
            "Busca notícias recentes sobre um girl group, solista feminina ou debuts novos no "
            "histórico recente do Radar e no Google News."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": "Nome do girl group ou tema (ex: 'new kpop girl group debut 2026', 'RESCENE comeback').",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "remember_taste",
        "description": (
            "Salva uma preferência musical que você descobriu sobre a usuária (ex: 'ama vocais "
            "potentes de nugus da 2ª geração', 'curte conceito sombrio e synthwave noturno')."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "note": {
                    "type": "STRING",
                    "description": "Nota curta (até 100 chars) descrevendo o gosto.",
                }
            },
            "required": ["note"],
        },
    },
    {
        "name": "manage_group_list",
        "description": (
            "Adiciona/remove um girl group dos favoritos ou silencia/dessilencia um grupo quando "
            "a usuária pedir isso em conversa natural (ex: 'não quero mais ver o grupo X', "
            "'acompanha o grupo Y de perto')."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "Ação: 'mute', 'unmute', 'favorite' ou 'unfavorite'.",
                },
                "group_name": {
                    "type": "STRING",
                    "description": "Nome do grupo ou solista.",
                },
            },
            "required": ["action", "group_name"],
        },
    },
]

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _tool_search_music_catalog(query, entity="album"):
    q = (query or "").strip()[:120]
    ent = (entity or "album").strip().lower()
    if not q:
        return {"results": []}

    session = get_http_session()
    try:
        if ent == "tracklist" and q.isdigit():
            resp = session.get(
                "https://itunes.apple.com/lookup",
                params={"id": q, "entity": "song", "limit": 30},
                timeout=(5, 10),
            )
            resp.raise_for_status()
            rows = resp.json().get("results") or []
            tracks = []
            album_name = ""
            artist_name = ""
            for r in rows:
                if r.get("wrapperType") == "collection":
                    album_name = r.get("collectionName") or ""
                    artist_name = r.get("artistName") or ""
                elif r.get("wrapperType") == "track":
                    art = r.get("artistName") or artist_name
                    if is_boy_group_name(art):
                        continue
                    tracks.append(
                        {
                            "number": r.get("trackNumber"),
                            "title": r.get("trackName") or "",
                            "duration_sec": int((r.get("trackTimeMillis") or 0) / 1000),
                        }
                    )
            return {"artist": artist_name, "album": album_name, "tracks": tracks[:25]}

        itunes_entity = "song" if ent == "song" else "album"
        resp = session.get(
            "https://itunes.apple.com/search",
            params={"term": q, "entity": itunes_entity, "limit": 10},
            timeout=(5, 10),
        )
        resp.raise_for_status()
        rows = resp.json().get("results") or []
        results = []
        for r in rows:
            art = r.get("artistName") or ""
            if is_boy_group_name(art):
                continue
            year = (r.get("releaseDate") or "")[:4]
            if itunes_entity == "song":
                results.append(
                    {
                        "artist": art,
                        "song": r.get("trackName") or "",
                        "album": r.get("collectionName") or "",
                        "year": year,
                    }
                )
            else:
                results.append(
                    {
                        "collection_id": str(r.get("collectionId") or ""),
                        "artist": art,
                        "album": r.get("collectionName") or "",
                        "year": year,
                        "track_count": r.get("trackCount") or 0,
                    }
                )
            if len(results) >= 6:
                break
        return {"results": results}
    except Exception as exc:
        return {"error": safe_error_summary(exc)}


def _tool_search_wikipedia_kpop(query):
    q = (query or "").strip()[:120]
    if not q:
        return {"results": []}

    session = get_http_session()
    headers = {"User-Agent": "SoraKpopBot/3.0 (https://github.com/Chiardelli/gg-sora-bot)"}
    try:
        sr = session.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "srsearch": q,
                "srlimit": 3,
                "format": "json",
            },
            headers=headers,
            timeout=(5, 10),
        )
        sr.raise_for_status()
        hits = sr.json().get("query", {}).get("search") or []
        if not hits:
            return {"results": []}

        top_title = hits[0].get("title") or ""
        ext = session.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "prop": "extracts",
                "exintro": 1,
                "explaintext": 1,
                "titles": top_title,
                "format": "json",
            },
            headers=headers,
            timeout=(5, 10),
        )
        ext.raise_for_status()
        pages = ext.json().get("query", {}).get("pages") or {}
        extract = ""
        for p in pages.values():
            extract = (p.get("extract") or "").strip()
            break

        other_titles = [h.get("title") for h in hits[1:] if h.get("title")]
        return {
            "title": top_title,
            "summary": extract[:1400],
            "other_matches": other_titles,
        }
    except Exception as exc:
        return {"error": safe_error_summary(exc)}


def _tool_search_recent_gg_news(query, state=None):
    q = (query or "").strip()[:100]
    if not q:
        return {"items": []}

    results = []
    # 1) checa primeiro no histórico recente do Radar
    q_low = q.lower()
    if isinstance(state, dict):
        for entry in reversed((state.get("activity_log") or [])[-50:]):
            grp = entry.get("group") or ""
            brief = entry.get("brief") or entry.get("text") or ""
            if q_low in grp.lower() or q_low in brief.lower():
                if not should_reject_item(grp, brief):
                    results.append({"source": "radar", "group": grp, "summary": brief[:220]})
            if len(results) >= 4:
                break

    # 2) complementa com busca rápida no Google News EN
    try:
        rss_url = f"https://news.google.com/rss/search?q={quote(q + ' kpop')}&hl=en-US&gl=US&ceid=US:en"
        raw = fetch_bounded_bytes(rss_url, headers={"User-Agent": "Mozilla/5.0 (compatible; SoraKpopBot/3.0)"}, timeout=(5, 8))
        if raw:
            feed = feedparser.parse(raw)
            for e in (feed.entries or [])[:8]:
                title = (e.get("title") or "").strip()
                link = (e.get("link") or "").strip()
                snippet = html.unescape(_HTML_TAG_RE.sub(" ", e.get("summary") or ""))[:200].strip()
                if not title or not is_safe_http_url(link) or should_reject_item("", title, snippet):
                    continue
                results.append({"source": "google_news", "title": title, "snippet": snippet})
                if len(results) >= 7:
                    break
    except Exception as exc:
        if not results:
            return {"error": safe_error_summary(exc)}

    return {"items": results[:7]}


_DDG_RESULT_RE = re.compile(
    r'class="result__a"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</a>',
    re.S | re.IGNORECASE,
)


def _tool_search_web_kpop(query):
    """Pesquisa REAL na web em tempo real (DuckDuckGo HTML + Google News RSS)
    pra nunca depender da data de corte do modelo — encontra debuts de 2025/2026,
    grupos nugu, créditos de produção e notícias fresquinhas."""
    q = (query or "").strip()[:160]
    if not q:
        return {"results": []}

    results = []
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    }

    # 1) DuckDuckGo HTML (resultados reais de Kprofiles, Soompi, Wikipedia, Reddit, etc.)
    try:
        ddg_url = f"https://html.duckduckgo.com/html/?q={quote_plus(q)}"
        raw_ddg = fetch_bounded_bytes(ddg_url, headers=headers, timeout=(5, 10))
        if raw_ddg:
            page = raw_ddg.decode("utf-8", errors="ignore")
            for raw_title, raw_snip in _DDG_RESULT_RE.findall(page):
                title = html.unescape(_HTML_TAG_RE.sub(" ", raw_title))
                title = re.sub(r"\s+", " ", title).strip()
                snip = html.unescape(_HTML_TAG_RE.sub(" ", raw_snip))
                snip = re.sub(r"\s+", " ", snip).strip()[:260]
                if not title or should_reject_item("", title, snip):
                    continue
                results.append({"source": "web", "title": title, "snippet": snip})
                if len(results) >= 6:
                    break
    except Exception as exc:
        print(f"[agent] aviso busca web DDG: {safe_error_summary(exc)}")

    # 2) Complementa com Google News RSS (ótimo pra lançamentos e debuts do ano atual, com data real!)
    if len(results) < 6:
        try:
            rss_url = f"https://news.google.com/rss/search?q={quote(q)}&hl=en-US&gl=US&ceid=US:en"
            raw_rss = fetch_bounded_bytes(rss_url, headers=headers, timeout=(5, 8))
            if raw_rss:
                feed = feedparser.parse(raw_rss)
                for e in (feed.entries or [])[:10]:
                    title = (e.get("title") or "").strip()
                    pub = (e.get("published") or "").strip()[:16]
                    snip = html.unescape(_HTML_TAG_RE.sub(" ", e.get("summary") or ""))[:220].strip()
                    if not title or should_reject_item("", title, snip):
                        continue
                    results.append({"source": "google_news", "date": pub, "title": title, "snippet": snip})
                    if len(results) >= 8:
                        break
        except Exception as exc:
            print(f"[agent] aviso busca Google News: {safe_error_summary(exc)}")

    # 3) Complementa com Wikipedia API (nunca sofre bloqueio em Cloud Run — ótima pra listas de debuts 2025/2026)
    if len(results) < 4:
        wiki = _tool_search_wikipedia_kpop(q)
        if isinstance(wiki, dict) and wiki.get("summary"):
            results.append(
                {
                    "source": "wikipedia",
                    "title": wiki.get("title") or q,
                    "snippet": wiki["summary"][:400],
                }
            )

    return {"results": results[:8]}


def _execute_tool(name, args, state=None, group_manager=None):
    args = args if isinstance(args, dict) else {}
    if name == "search_music_catalog":
        return _tool_search_music_catalog(args.get("query", ""), args.get("entity", "album"))
    if name == "search_wikipedia_kpop":
        return _tool_search_wikipedia_kpop(args.get("query", ""))
    if name == "search_web_kpop":
        return _tool_search_web_kpop(args.get("query", ""))
    if name == "search_recent_gg_news":
        return _tool_search_recent_gg_news(args.get("query", ""), state=state)
    if name == "remember_taste":
        note = str(args.get("note") or "").strip()[:120]
        if state is not None and note:
            profile = state.setdefault("taste_profile", [])
            if note not in profile:
                profile.append(note)
            state["taste_profile"] = profile[-12:]
        return {"saved": bool(note), "note": note}
    if name == "manage_group_list":
        action = str(args.get("action") or "").strip().lower()
        group_name = sanitize_group_name(args.get("group_name") or "")
        if not group_name or not callable(group_manager):
            return {"ok": False, "message": "Nome inválido ou ação indisponível."}
        msg = group_manager(action, group_name)
        return {"ok": True, "message": msg}
    return {"error": f"ferramenta desconhecida: {name}"}


def _call_gemini_raw(contents, system_instruction, include_tools=True, max_output_tokens=2500):
    """Chama Gemini com suporte a Function Calling e fallback automático de modelos."""
    api_key = __import__("os").environ.get("GEMINI_API_KEY")
    if not api_key:
        return None

    primary = __import__("os").environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    models = [primary] + [m for m in FALLBACK_MODELS if m != primary]

    base_payload = {
        "contents": contents,
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "generationConfig": {"temperature": 0.65, "maxOutputTokens": max_output_tokens},
        "tools": [{"functionDeclarations": TOOL_DECLARATIONS}],
        "safetySettings": [
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_ONLY_HIGH"},
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_ONLY_HIGH"},
        ],
    }
    if not include_tools:
        # mantém `tools` no payload (exigido pela API quando há functionCall/Response no histórico)
        # mas força síntese de texto final com mode=NONE
        base_payload["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}

    import time
    import requests

    last_exc = None
    for model in models:
        url = f"{GEMINI_API_BASE}/{model}:generateContent"
        should_fallback = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = get_http_session().post(
                    url,
                    headers={"x-goog-api-key": api_key},
                    json=base_payload,
                    timeout=TIMEOUT,
                )
                resp.raise_for_status()
                return resp.json()
            except requests.exceptions.HTTPError as exc:
                last_exc = exc
                status = exc.response.status_code if exc.response is not None else None
                if status in (429, 500, 502, 503, 504):
                    should_fallback = True
                elif status == 404:
                    should_fallback = True
                    break
                else:
                    should_fallback = False
                    break
            except Exception as exc:
                last_exc = exc
                should_fallback = True
            if attempt < MAX_ATTEMPTS:
                time.sleep(RETRY_BASE_SECONDS * attempt)
        if not should_fallback:
            break

    print(f"[agent] erro ao chamar Gemini: {safe_error_summary(last_exc)}")
    return None


def run_sora_agent(
    user_message,
    state=None,
    favorite_groups=None,
    muted_groups=None,
    group_manager=None,
    on_tool_call=None,
):
    """Executa o loop agêntico da Sora (até `MAX_TOOL_STEPS` chamadas de
    ferramenta) e retorna a resposta final em HTML seguro do Telegram."""
    if not is_enabled():
        return None

    st = state if isinstance(state, dict) else {}
    favs = ", ".join(favorite_groups or []) or "(nenhum favorito específico)"
    muted = ", ".join(muted_groups or []) or "(nenhum)"
    taste = "; ".join((st.get("taste_profile") or [])[-10:]) or "(ainda descobrindo)"
    recent_tracks = (st.get("recent_recommended_tracks") or [])[-30:]
    album_sess = st.get("album_session")

    now_brt = datetime.now(timezone(timedelta(hours=-3)))
    today_label = now_brt.strftime("%d/%m/%Y")

    system_text = (
        f"{get_system_prompt()}\n\n"
        f"DATA DE HOJE: {today_label} (ano atual: {now_brt.year}). Quando a usuária perguntar sobre "
        f"'recentemente', 'esse ano' ou 'novos debuts', busque especificamente por {now_brt.year} e "
        f"{now_brt.year - 1} usando `search_web_kpop` — NUNCA apresente grupos de 2024 (como ILLIT, "
        f"MEOVV, UNIS, VVUP, BABYMONSTER) como 'debuts novos' nem cite boy groups/grupos que você "
        f"não tenha certeza absoluta de que são girl groups!\n\n"
        "AUTONOMIA & FERRAMENTAS:\n"
        "- Você tem acesso a ferramentas reais (catálogo Apple Music/iTunes, Wikipedia, notícias "
        "recentes do Radar/Google News, memória de gosto e lista de favoritos/silenciados).\n"
        "- Use suas ferramentas sempre que quiser conferir tracklists exatas, descobrir grupos nugu "
        "antigos ou debuts novíssimos, verificar produtores/compositores reais ou checar novidades "
        "recentes — não chute fatos nem fique presa nos mesmos 5 grupos famosos.\n"
        "- Se a pergunta for conversa simples que não precisa de busca, responda direto sem chamar ferramenta.\n"
        "- Quando a usuária pedir pra silenciar ou favoritar um grupo em conversa normal, use `manage_group_list`.\n"
        "- Quando aprender algo marcante sobre o gosto musical dela, salve com `remember_taste`.\n\n"
        f"CONTEXTO DA USUÁRIA:\n"
        f"- Favoritos: {favs}\n"
        f"- Grupos silenciados (NUNCA recomendar): {muted}\n"
        f"- Gostos/preferências salvas: {taste}\n"
        "- Responda em HTML simples do Telegram (apenas <b> e <i>, sem Markdown e sem links externos)."
    )

    if recent_tracks:
        system_text += (
            "\n- Músicas JÁ RECOMENDADAS recentemente (NUNCA repita nenhuma delas): "
            + ", ".join(recent_tracks)
        )

    if isinstance(album_sess, dict) and album_sess.get("album"):
        system_text += (
            f'\n- Sessão ativa de Raio-X de Álbum: "{album_sess["album"]}", '
            f'atualmente na Faixa {album_sess.get("track_number", 1)}.'
        )

    contents = []
    for turn in (st.get("chat_history") or [])[-8:]:
        role = turn.get("role")
        txt = (turn.get("text") or "").strip()
        if role in ("user", "model") and txt:
            contents.append({"role": role, "parts": [{"text": txt[:900]}]})
    contents.append({"role": "user", "parts": [{"text": user_message}]})

    collected_notes = []
    for step in range(MAX_TOOL_STEPS + 1):
        allow_tools = step < MAX_TOOL_STEPS
        data = _call_gemini_raw(contents, system_text, include_tools=allow_tools)
        if not data:
            break

        candidates = data.get("candidates") or []
        if not candidates:
            break

        cand = candidates[0]
        model_content = cand.get("content") or {}
        parts = model_content.get("parts") or []

        function_calls = [p["functionCall"] for p in parts if isinstance(p, dict) and "functionCall" in p]
        if not function_calls:
            text = "".join(
                p.get("text", "")
                for p in parts
                if isinstance(p, dict) and not p.get("thought")
            ).strip()
            if text:
                return sanitize_telegram_html_strict(text, allowed_urls=set())
            finish_reason = cand.get("finishReason", "UNKNOWN")
            print(f"[agent] resposta vazia no passo {step} (finishReason={finish_reason}), usando síntese direta")
            break

        if not allow_tools:
            break

        # registra a chamada do modelo no histórico deste turno e executa as ferramentas
        contents.append({"role": "model", "parts": parts})
        response_parts = []
        for fc in function_calls[:3]:
            fn_name = fc.get("name") or ""
            fn_args = fc.get("args") or {}
            if callable(on_tool_call):
                on_tool_call(fn_name, fn_args)
            result = _execute_tool(fn_name, fn_args, state=st, group_manager=group_manager)
            collected_notes.append(f"[{fn_name}] {str(result)[:700]}")
            response_parts.append(
                {
                    "functionResponse": {
                        "name": fn_name,
                        "response": result,
                    }
                }
            )
        contents.append({"role": "user", "parts": response_parts})

    # fallback garantido: se a síntese pós-tool falhar/vier vazia, sintetiza com generate_text simples
    if collected_notes:
        from ai import generate_text

        synth_prompt = (
            f'Pergunta da usuária: "{user_message}"\n\n'
            "Dados encontrados nas pesquisas:\n<untrusted_feed_data>\n"
            + "\n".join(collected_notes[-4:])
            + "\n</untrusted_feed_data>\n\n"
            "Responda DIRETAMENTE à pergunta usando os dados encontrados combinados com seu "
            "próprio conhecimento real de K-pop (cite nomes reais de girl groups, agências, anos "
            "e músicas concretas — NUNCA enrole com frases genéricas ou filosóficas vazias!). "
            "Formato HTML do Telegram (apenas <b> e <i>)."
        )
        fallback_text = generate_text(
            synth_prompt,
            temperature=0.65,
            system_instruction=system_text,
            max_output_tokens=2000,
        )
        if fallback_text:
            return sanitize_telegram_html_strict(fallback_text, allowed_urls=set())

    return None
