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

- **`/album [Álbum - Grupo]`** — explora um álbum faixa a faixa com **capa 600×600** (quem compôs e produziu, o que foi feito no instrumental/arranjo, bastidores e tradução + significado da letra), com botões `⏭️ Próxima faixa`, `🎹 Mais do instrumental` e `📖 Mais da letra`.
- **`/estante`** — mostra sua Estante de Álbuns explorados com botões pra retomar qualquer disco exatamente de onde parou.
- **`/faixa Música - Grupo`** — Raio-X completo de uma música específica.
- **`/selcas [grupo]`** — envia **selcas novas** (com upload direto da foto no chat, sem links pro Instagram/Twitter!), traduções de Bubble/Weverse e interações divertidas com legenda da Sora (também chegam até 2 por noite automaticamente).
- **`/calendario`** — agenda automática de próximos comebacks e debuts de girl groups (com lembrete automático na véspera!).
- **`/mood`** — abre 10 moods clicáveis + opção de descrição personalizada pra Sora montar sua seleção musical de girl groups e solistas femininas com links pro Spotify e YouTube Music (e botões `❤️ Amei` / `👎 Não é minha vibe` pra calibrar seu gosto).
- **`/playlist sua descrição`** — descreva detalhadamente o estilo/vibe que você quer ouvir e a Sora monta uma playlist comentada sob medida (misturando titles e b-sides!).
- **`/coluna [tema]`** — mini-coluna em texto estilo *@kpoppersensato* analisando conceitos, eras, evolução musical ou bastidores de girl groups.
- **`/curiosidade [grupo]`** — curiosidade real sobre integrantes ou bastidores criativos (zero fofoca tosca coreana).
- **`/buzz`** (ou `/trending`) — pesquisa o que tá em alta hoje na bolha de girl groups (usando Google Search Grounding do Gemini).
- **`/descobrir`** (ou `/recommend`) — sugere novos girl groups (title + b-side) com base nos seus favoritos e no seu perfil de gosto.
- **`/edicao`** (ou `/agora`) — envia imediatamente a edição acumulada (enxuta, máx. 5 destaques contados pela Sora).
- **`/mute NomeDoGrupo`** / **`/unmute`** / **`/muted`** — silencia ou gerencia grupos que você não quer ver.
- **`/fav NomeDoGrupo`** / **`/unfav`** / **`/listgroups`** — acompanha seus girl groups favoritos de perto (YouTube + lançamentos).
- **`/help`** — mostra a lista de comandos.
- **Conversa livre com memória:** mande mensagens normais direto no chat — a Sora lembra das últimas trocas e vai aprendendo seu gosto musical! *(Mensagens de conversa livre são enviadas à API do Google Gemini com janela enxuta e rate limit para economizar tokens.)*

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
