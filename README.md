# Sora

> Seu radar de girl groups de K-pop no Telegram — feito pra ficar bem informada sem precisar de redes sociais. ˚.🎀༘⋆

## O que é

A Sora acompanha a cena de **girl groups de K-pop** (+ solistas femininas) e entrega tudo mastigado no Telegram, sem boy groups, sem ruído de timeline e sem links gigantes poluindo o chat.

Ela trabalha em **2 camadas**:

1. **📡 Radar Geral de Girl Groups (automático):** monitora fontes agregadoras da cena K-pop (Soompi, NME K-pop e Reddit `r/kpop`), filtra 100% de boy groups/solistas masculinos via IA, cobre novos debuts automaticamente e respeita sua lista de silenciados (`/mute`).
2. **💖 Favoritos (opcional, via `/fav` ou `config/groups.yaml`):** acompanha seus grupos preferidos bem de perto — YouTube (classificando MV oficial, Teaser, Vídeo e Shorts agrupados), iTunes/Apple Music (com capa em alta resolução e botões diretos pro Spotify e YouTube Music), Google News e Melon Top 100.

## Ritmo de entrega (anti-redes sociais)

- **🎬💿 Plantão imediato:** saiu **MV oficial novo** ou **álbum/single novo**? Chega na hora com capa/thumbnail e botões rápidos (`▶️ YouTube`, `🎧 Spotify`, `🍎 Apple Music`).
- **☀️🌙 Edições Diárias (Almoço às 12h e Noite às 20h BRT):** notícias, anúncios de comeback, teasers, charts e vídeos acumulam numa fila e saem como um boletim limpo, amigável e fácil de ler em 1 minuto — com links discretos em HTML e sem repetir o mesmo assunto ao longo dos dias.
- **🗞️ Resumo Semanal:** toda segunda-feira, uma retrospectiva real dos maiores acontecimentos e lançamentos da semana.

## Comandos no Telegram

- **`/mute NomeDoGrupo`** (ou `/block`) — silencia um grupo/solista do Radar e de todas as notificações.
- **`/unmute NomeDoGrupo`** — volta a mostrar um grupo silenciado.
- **`/muted`** — lista os grupos silenciados.
- **`/fav NomeDoGrupo`** (ou `/addgroup`) — adiciona aos seus Favoritos (busca YouTube e iTunes automaticamente).
- **`/unfav NomeDoGrupo`** (ou `/removegroup`) — remove dos Favoritos.
- **`/listgroups`** — mostra o status do Radar, seus Favoritos e grupos silenciados.
- **`/edicao`** (ou `/agora`) — envia imediatamente o que já acumulou pra próxima edição.
- **`/recommend`** — sugere novos girl groups/solistas femininas parecidos com o seu gosto.
- **`/pausegroup Nome`** / **`/resumegroup Nome`** — pausa/reativa um grupo favorito.
- **`/help`** — mostra a lista de comandos.
- **Conversa livre:** pode mandar uma pergunta normal direto no chat (ex: *"o que rolou com o IVE essa semana?"*) sem precisar digitar `/ask`! *(Mensagens de conversa livre são enviadas à API do Google Gemini com limite de tamanho e rate limit.)*

## O que ela monitora

| Fonte | O que detecta | Precisa de quê |
|---|---|---|
| Radar Geral (`kpop_radar.py`) | MVs, lançamentos, comebacks, debuts e notícias de todos os girl groups (Soompi, NME, r/kpop) | `GEMINI_API_KEY` (recomendada pro filtro inteligente anti-boygroup e resumos em pt-BR) |
| YouTube (Favoritos) | MVs oficiais (urgente!), Teasers, Vídeos e Shorts agrupados | `YOUTUBE_API_KEY` (gratuita) |
| iTunes/Apple Music (Favoritos) | Álbuns/singles novos com capa 600×600 + links Spotify/YT Music | Nada (API pública) |
| Google News (Favoritos) | Notícias em pt-BR, en-US, ko e ja resumidas e deduplicadas | Nada (RSS público) |
| Melon Top 100 (Favoritos) | Estreias no Top 100 (com cooldown anti-oscilação), Top 10 e #1 | Nada |

## Configuração & Secrets no GitHub

No repositório: **Settings > Secrets and variables > Actions > New repository secret**:

- `TELEGRAM_BOT_TOKEN` — token do [@BotFather](https://t.me/BotFather)
- `TELEGRAM_CHAT_ID` — seu chat ID (via [@userinfobot](https://t.me/userinfobot))
- `GEMINI_API_KEY` — chave gratuita do [Google AI Studio](https://aistudio.google.com/apikey) (habilita curadoria anti-boygroup, resumos em pt-BR, deduplicação entre execuções, Edições Diárias com a voz da Sora e conversa livre)
- `YOUTUBE_API_KEY` — opcional, usada pros canais de YouTube dos seus grupos favoritos

Em `config/groups.yaml` você pode ajustar preferências como `edition_hours` (padrão `[12, 20]` BRT), `include_female_soloists` (`true`/`false`), `instant_mv_and_releases` (`true`/`false`) e `muted_groups`.

## Rodando localmente & Testes

```bash
python -m venv .venv
source .venv/bin/activate  # no Windows: .venv\Scripts\activate
pip install -r requirements.txt
python tests/test_logic.py
```

Para testar o envio imediato de uma edição acumulada localmente:

```bash
FORCE_SEND_EDITION=1 python src/main.py
```

## Onde ficam seus dados

`config/groups_bot.yaml` (favoritos e silenciados adicionados via Telegram) e `state/seen.json` (histórico, fila da próxima edição e cache) ficam fora do git, preservados no cache privado do GitHub Actions com grupo de concorrência unificado (`sora-state`) entre os workflows.
