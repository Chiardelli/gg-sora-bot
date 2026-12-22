# Sora

> Sua companheira editorial e interativa de **girl groups e solistas femininas de K-pop** no Telegram, feita pra ficar bem informada e explorar música de verdade sem precisar de redes sociais. ˚.🎀༘⋆

---

## O que é

A **Sora** acompanha a cena feminina de K-pop da **2ª geração (incluindo grupos nugu e joias escondidas) até os debuts mais recentes**, entregando tudo mastigado no Telegram com **zero boy groups**, **zero fofoca tosca coreana** e **zero links poluindo o chat**.

Ela combina **3 pilares**:

1. **Radar Geral de Girl Groups (automático):** monitora fontes agregadoras (Soompi, NME K-pop, `r/kpop` e `r/kpopthoughts`), aplica filtro determinístico + IA para bloquear 100% de boy groups/solistas masculinos, cobre novos debuts automaticamente e respeita sua lista de silenciados (`/mute`).
2. **Favoritos (opcional, via `/fav` ou `config/groups.yaml`):** acompanha seus grupos preferidos de perto — YouTube (classificando MV oficial, Teaser, Vídeo e Shorts agrupados), iTunes/Apple Music (capa em alta resolução + botões pro Spotify e YouTube Music), Google News e Melon Top 100.
3. **Modo Agêntico & Conversa com Memória:** ao conversar livremente, a Sora decide sozinha quando pesquisar catálogos musicais (iTunes), Wikipedia, web ao vivo (DuckDuckGo + Google News) e radar de notícias — e vai aprendendo seu gosto musical com o tempo.

---

## Ritmo de entrega (anti-redes sociais)

- **Plantão imediato:** saiu **MV oficial novo** ou **álbum/single novo**? Chega na hora com capa/thumbnail e botões rápidos (`▶️ YouTube`, `🎧 Spotify`, `🍎 Apple Music`).
- **☀️🌙 Edições Diárias (Almoço às 12h e Noite às 20h BRT):** notícias, anúncios de comeback, teasers, charts e vídeos acumulam numa fila e saem como um boletim limpo e fácil de ler — sem repetir o mesmo assunto ao longo dos dias. À noite também inclui pílula editorial, lembrete de véspera de comebacks e até 2 selcas/traduções de Bubble novas.
- **🎧 Check-in de Mood (Sexta às 17h BRT):** pergunta como está seu mood da semana com botões clicáveis para montar sua playlist.
- **🗞️ Resumo Semanal (Segunda-feira):** retrospectiva editorial dos maiores acontecimentos e lançamentos da semana.

---

## Comandos no Telegram

| Comando | O que faz |
|---|---|
| `/album Álbum - Grupo` | Explora um álbum **faixa a faixa** com **capa 600×600**: quem compôs e produziu, segredos do instrumental/arranjo, bastidores e tradução + significado da letra — com botões `⏭️ Próxima faixa`, `🎹 Mais do instrumental` e `📖 Mais da letra`. |
| `/estante` | Mostra sua **Estante de Álbuns** explorados com botões pra retomar qualquer disco exatamente de onde parou. |
| `/faixa Música - Grupo` | Raio-X completo de uma música específica (produção, instrumental, história e letra). |
| `/selcas [grupo]` | Envia **selcas novas** (upload direto da foto no chat, sem links pro Instagram/Twitter!), traduções de Bubble/Weverse e interações divertidas com legenda da Sora — filtra pela data `YYMMDD` pra barrar throwbacks. |
| `/calendario` | Agenda automática dos próximos comebacks e debuts de girl groups (com lembrete automático na véspera). |
| `/mood` | Abre **10 moods clicáveis** + opção de **descrever sua própria vibe** pra Sora montar sua seleção com links pro Spotify e YouTube Music (e botões `❤️ Amei` / `👎 Não é minha vibe` pra calibrar seu gosto). |
| `/playlist descrição` | Descreva o estilo/clima/referências que você quer ouvir e a Sora monta uma playlist comentada sob medida (misturando titles e b-sides, sem repetir faixas recentes). |
| `/coluna [tema]` | Mini-coluna editorial analisando conceitos, eras, produção musical ou bastidores da indústria de girl groups. |
| `/curiosidade [grupo]` | Curiosidade real sobre integrantes ou bastidores criativos (zero fofoca vazia). |
| `/buzz` (ou `/trending`) | Pesquisa o que está em alta hoje na bolha de girl groups. |
| `/descobrir` (ou `/recommend`) | Sugere novos girl groups (title + b-side) com base nos seus favoritos e no seu perfil de gosto. |
| `/edicao` (ou `/agora`) | Envia imediatamente a edição acumulada. |
| `/mute` / `/unmute` / `/muted` | Silencia ou gerencia grupos que você não quer receber. |
| `/fav` / `/unfav` / `/listgroups` | Gerencia seus girl groups favoritos monitorados de perto. |
| `/help` | Mostra a lista de comandos. |
| *Mensagem livre* | Converse normalmente no chat — a Sora pesquisa ao vivo quando precisa, lembra do contexto e salva suas preferências! |

---

## O que ela monitora

| Fonte | O que detecta | Precisa de quê |
|---|---|---|
| Radar Geral (`src/sources/kpop_radar.py`) | MVs, lançamentos, comebacks, debuts e notícias de girl groups (Soompi, NME, `r/kpop`, `r/kpopthoughts`) | `GEMINI_API_KEY` (recomendada) |
| Selcas & Bubble (`src/sources/sns_selcas.py`) | Selcas novas (filtro `YYMMDD` ≤ 2 dias), traduções de Bubble/Weverse e interações com upload direto da imagem | Nada (RSS público + fallback de bytes) |
| Calendário (`src/comeback_calendar.py`) | Datas de comebacks/debuts extraídas de notícias + busca ao vivo + lembrete na véspera | Nada (IA opcional pra extração) |
| Busca Agêntica (`src/agent.py`) | Catálogo iTunes, Wikipedia, DuckDuckGo e Google News ao vivo (cobre de 2ª geração a debuts atuais) | `GEMINI_API_KEY` |
| YouTube (`src/sources/youtube.py`) | MVs oficiais (plantão imediato), Teasers, Vídeos e Shorts agrupados dos favoritos | `YOUTUBE_API_KEY` (opcional/gratuita) |
| iTunes/Apple Music (`src/sources/itunes.py`) | Álbuns/singles novos + capas 600×600 + links Spotify/YT Music | Nada (API pública) |
| Google News (`src/sources/google_news.py`) | Notícias dos favoritos em pt-BR, en-US, ko e ja resumidas e deduplicadas | Nada (RSS público) |
| Melon Top 100 (`src/sources/melon.py`) | Estreias no Top 100 (com cooldown anti-oscilação), Top 10 e #1 | Nada |

---

## Como usar (Fork + GitHub Actions)

O projeto roda **100% grátis** no GitHub Actions (sem precisar de servidor próprio):

1. **Faça um fork** deste repositório.
2. Crie um bot no Telegram falando com o [@BotFather](https://t.me/BotFather) e pegue seu Chat ID com o [@userinfobot](https://t.me/userinfobot).
3. Gere uma chave gratuita do Gemini no [Google AI Studio](https://aistudio.google.com/apikey).
4. No seu fork, vá em **Settings → Secrets and variables → Actions → New repository secret** e adicione:
   - `TELEGRAM_BOT_TOKEN` — token do BotFather *(obrigatório)*
   - `TELEGRAM_CHAT_ID` — seu chat ID *(obrigatório)*
   - `GEMINI_API_KEY` — chave da API do Gemini *(altamente recomendada)*
   - `YOUTUBE_API_KEY` — chave da YouTube Data API v3 *(opcional, para monitorar canais dos favoritos)*
   - `SORA_CUSTOM_PROMPT` — persona/tom de voz customizado da Sora *(opcional — veja abaixo)*
5. Ajuste preferências opcionais em [`config/groups.yaml`](config/groups.yaml) (`edition_hours`, `include_female_soloists`, `selcas_enabled`, `calendar_reminders_enabled`, `muted_groups`, etc.).
6. *(Opcional — respostas rápidas em ~2–4s no Telegram)* Por padrão o chat via GitHub Actions leva ~20–30s por causa do *cold start* da VM. Para respostas em **~2–4 segundos** usando 100% do mesmo código Python:
   - Suba o [`Dockerfile`](Dockerfile) (que roda [`src/webhook_server.py`](src/webhook_server.py)) no **Google Cloud Run**, **Fly.io**, **Railway** ou **Render**, configurando as mesmas variáveis de ambiente + `TELEGRAM_WEBHOOK_SECRET`;
   - *(Opcional)* Crie um **GitHub Gist privado** com um arquivo `seen.json` (`{}`) e adicione `STATE_GIST_ID` + `STATE_GIST_TOKEN` (PAT com escopo `gist`) tanto no servidor quanto nos Secrets do GitHub Actions — assim o chat rápido e as edições das 12h/20h compartilham a mesma memória, estante e calendário;
   - Aponte o webhook do Telegram direto para a URL do servidor:
     ```bash
     curl -X POST "https://api.telegram.org/bot<SEU_TOKEN>/setWebhook" \
       -H "Content-Type: application/json" \
       -d '{"url":"https://<SEU_SERVICO>/webhook","secret_token":"<SEU_WEBHOOK_SECRET>"}'
     ```
   - Defina a variável `USE_TELEGRAM_WEBHOOK=true` em **Settings → Secrets and variables → Actions → Variables** (assim o cron horário não disputa `getUpdates` com o webhook).
   - *(Alternativa sem container)* Também continua disponível o relay via Cloudflare Worker em [`cloudflare-worker/`](cloudflare-worker/).

---

## Personalizando a voz da Sora (sem subir pro Git)

O repositório já vem com um prompt padrão pronto pra uso em [`src/ai.py`](src/ai.py) (`DEFAULT_SORA_SYSTEM_PROMPT`). Se você quiser dar um tom de voz próprio pra sua Sora **mantendo o prompt privado**:

- **No GitHub Actions:** crie o Secret `SORA_CUSTOM_PROMPT` com as instruções da sua persona.
- **Localmente:** crie o arquivo `config/persona_local.txt` (já listado no `.gitignore`) ou defina `SORA_CUSTOM_PROMPT` no seu `.env`.

A prioridade de carregamento é: `SORA_CUSTOM_PROMPT` (env/secret) → `config/persona_local.txt` → `DEFAULT_SORA_SYSTEM_PROMPT`.

---

## Rodando localmente & Modo Terminal Interativo

Você pode conversar com a Sora e testar todos os comandos (`/mood`, `/album`, `/estante`, `/selcas`, `/calendario`, `/coluna`, etc.) direto no terminal, sem precisar configurar Telegram:

```bash
python -m venv .venv
source .venv/bin/activate  # no Windows: .venv\Scripts\activate
pip install -r requirements.txt

# Rodar a bateria completa de testes (25 suítes, 100% offline)
python tests/test_logic.py

# Conversar com a Sora no terminal (Windows PowerShell: $env:GEMINI_API_KEY="sua-chave")
GEMINI_API_KEY="sua-chave" python src/cli_chat.py
```

Para testar o envio imediato de uma edição acumulada localmente:

```bash
FORCE_SEND_EDITION=1 python src/main.py
```

---

## Onde ficam seus dados privados

`config/groups_bot.yaml` (favoritos e silenciados via Telegram), `config/persona_local.txt` (seu prompt local) e `state/seen.json` (histórico, perfil de gosto, estante de álbuns, calendário e fila da próxima edição) ficam **fora do Git** (`.gitignore`), preservados no cache privado do GitHub Actions com grupo de concorrência unificado (`sora-state`) entre os workflows.
