"""Suíte de testes automatizados da Sora (100% offline, sem credenciais reais).

Valida:
- modelo estruturado `UpdateItem` e persistência de `state`;
- envio HTML seguro no Telegram (incluindo fallback automático em erro 400,
  plantão com foto/botões e agrupamento de Shorts);
- cliente de IA (retry em HTTP 429, curadoria em lote, filtro anti-boygroup,
  validação de links sem quebrar com `<a href>` ou pontuação);
- Radar Geral de Girl Groups (Soompi/NME/r/kpop, opt-out `/mute`, favoritos);
- fontes de favoritos (YouTube com classificação MV/Short/Teaser e filtro de
  canal de agência, iTunes com proteção contra dump de discografia antiga,
  Google News em lote, Melon com cache por execução, cooldown e marcos);
- pipeline principal (Edições Diárias de Almoço e Noite + Plantão imediato de
  MV/álbum + `source_health` real);
- comandos no Telegram (`/mute`, `/unmute`, `/muted`, `/fav`, `/edicao`,
  conversa livre sem `/ask`, webhook);
- resumo semanal baseado nos eventos reais da semana.
"""
from datetime import datetime, timedelta, timezone
import json
import os
import sys
import tempfile
import time
import types
from unittest.mock import MagicMock, patch

import requests
import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import agent  # noqa: E402
import ai  # noqa: E402
import comeback_calendar  # noqa: E402
import config  # noqa: E402
import gg_filter  # noqa: E402
import main as main_mod  # noqa: E402
from models import UpdateItem, normalize_group_name  # noqa: E402
import process_webhook_update  # noqa: E402
import security  # noqa: E402
from sources import google_news, itunes, kpop_radar, melon, sns_selcas, youtube  # noqa: E402
from state import load_state, save_state  # noqa: E402
import telegram_commands  # noqa: E402
import telegram_notify  # noqa: E402
import weekly_digest  # noqa: E402

BRT = timezone(timedelta(hours=-3))


def test_state_roundtrip(tmp_path):
    path = os.path.join(tmp_path, "seen.json")
    save_state({"a": {"b": "c"}}, path=path)
    assert load_state(path=path) == {"a": {"b": "c"}}
    print("state roundtrip OK")


def test_config_settings_and_muted_groups(tmp_path):
    curated = os.path.join(tmp_path, "groups.yaml")
    bot = os.path.join(tmp_path, "groups_bot.yaml")
    with open(curated, "w", encoding="utf-8") as f:
        yaml.safe_dump(
            {
                "settings": {"edition_hours": [12, 20], "include_female_soloists": True},
                "muted_groups": ["Grupo Chato"],
                "groups": [{"name": "IVE"}],
            },
            f,
        )
    with open(bot, "w", encoding="utf-8") as f:
        yaml.safe_dump(
            {"muted_groups": ["grupo chato", "Outro Grupo"], "groups": [{"name": "aespa"}]},
            f,
        )

    groups = config.load_config(curated, bot)
    assert [g["name"] for g in groups] == ["IVE", "aespa"]

    muted = config.load_muted_groups(curated, bot)
    assert len(muted) == 2
    assert config.is_group_muted("grupo-chato", muted)
    assert config.is_group_muted("OUTRO GRUPO", muted)
    assert not config.is_group_muted("IVE", muted)

    settings = config.load_settings(curated, bot)
    assert settings["radar_enabled"] is True
    assert settings["edition_hours"] == [12, 20]
    print("config settings + muted groups OK")


def test_telegram_html_escaping_and_400_fallback():
    # caracteres que quebravam o antigo Markdown v1 (fromis_9, [MV], <tag>)
    escaped = telegram_notify.esc("fromis_9 [MV] <Supersonic> & *stars*")
    assert "&lt;Supersonic&gt;" in escaped
    assert "&amp;" in escaped

    # simula API retornando 400 na 1a tentativa (HTML) e 200 no fallback texto puro
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append(json)
        resp = MagicMock()
        if len(calls) == 1:
            resp.status_code = 400
            resp.text = "Bad Request: can't parse entities"
        else:
            resp.status_code = 200
            resp.text = '{"ok": true}'
        return resp

    with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}), \
         patch.object(security.get_http_session(), "post", side_effect=fake_post), \
         patch.object(telegram_notify.time, "sleep"):
        ok = telegram_notify.send_telegram_message("<b>Oi</b> fromis_9 <quebrado")

    assert ok is True
    assert len(calls) == 2
    assert calls[0].get("parse_mode") == "HTML"
    assert "parse_mode" not in calls[1]
    assert "fromis_9" in calls[1]["text"]
    print("telegram HTML escaping + 400 fallback OK")


def test_telegram_instant_alert_formatting():
    mv_item = UpdateItem(
        id="youtube:abc",
        group="IVE",
        source="youtube",
        kind="mv",
        title="HEYA Official MV",
        url="https://www.youtube.com/watch?v=abc",
        image_url="https://i.ytimg.com/vi/abc/maxresdefault.jpg",
        is_favorite=True,
        urgent=True,
    )
    caption, photo, markup = telegram_notify.format_instant_alert(mv_item)
    assert "MV novo" in caption and "IVE" in caption
    assert photo == mv_item.image_url
    assert markup["inline_keyboard"][0][0]["url"] == mv_item.url

    rel_item = UpdateItem(
        id="itunes:99",
        group="aespa",
        source="itunes",
        kind="release",
        title="Whiplash - EP",
        url="https://music.apple.com/album/99",
        summary="Álbum com 6 faixas",
        image_url="https://is1.mzstatic.com/600x600bb.jpg",
        is_favorite=True,
        urgent=True,
    )
    caption2, photo2, markup2 = telegram_notify.format_instant_alert(rel_item)
    assert "Lançamento" in caption2 and "Whiplash" in caption2
    assert photo2 == rel_item.image_url
    btn_labels = [b["text"] for b in markup2["inline_keyboard"][0]]
    assert any("Spotify" in b for b in btn_labels)
    assert any("Apple Music" in b for b in btn_labels)
    print("telegram instant alert formatting OK")


def test_telegram_edition_fallback_groups_favorites_radar_and_shorts():
    items = [
        UpdateItem(
            id="1", group="IVE", source="youtube", kind="video",
            title="IVE ON #42", url="https://youtu.be/1", summary="Bastidores IVE ON #42",
            is_favorite=True, duration_seconds=900, source_name="YouTube",
        ),
        UpdateItem(
            id="2", group="IVE", source="youtube", kind="short",
            title="#HEYA challenge 1", url="https://youtu.be/2", is_favorite=True,
        ),
        UpdateItem(
            id="3", group="IVE", source="youtube", kind="short",
            title="#HEYA challenge 2", url="https://youtu.be/3", is_favorite=True,
        ),
        UpdateItem(
            id="4", group="ILLIT", source="kpop_rss", kind="comeback",
            title="ILLIT comeback", url="https://soompi.com/illit",
            summary="Anunciou novo mini-álbum pra janeiro", is_favorite=False, source_name="Soompi",
        ),
    ]
    html_out = telegram_notify.format_edition_fallback(items, period="almoco", date_label="11/12")
    assert "Edição do Almoço" in html_out
    assert "Seus grupos" in html_out
    assert "Giro pelos Girl Groups" in html_out
    assert "2 Shorts novos" in html_out
    assert '<a href="https://soompi.com/illit">Soompi</a>' in html_out
    print("telegram edition fallback (favorites + radar + Shorts) OK")


def test_build_message_batches():
    assert telegram_notify.build_message_batches([]) == []
    small = telegram_notify.build_message_batches(["msg1", "msg2"])
    assert small == ["msg1\n\nmsg2"]
    big1 = "a" * 3000
    big2 = "b" * 3000
    batches = telegram_notify.build_message_batches([big1, big2])
    assert len(batches) == 2
    assert all(len(b) <= telegram_notify.TELEGRAM_MESSAGE_LIMIT for b in batches)
    print("build_message_batches OK")


def test_ai_retry_on_429_and_no_retry_on_400():
    attempts = []
    seen_headers = []

    def fake_post_429(url, headers=None, params=None, json=None, timeout=None):
        attempts.append(1)
        seen_headers.append((headers, params))
        resp = MagicMock()
        if len(attempts) == 1:
            resp.status_code = 429
            resp.headers = {"Retry-After": "1"}
            err = requests.exceptions.HTTPError("429 Too Many Requests", response=resp)
            resp.raise_for_status.side_effect = err
        else:
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": "ok!"}]}}]}
        return resp

    ai.reset_circuit_breaker()
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake-secret-key"}), \
         patch.object(security.get_http_session(), "post", side_effect=fake_post_429), \
         patch.object(ai.time, "sleep"):
        res = ai.generate_text("oi")
    assert res == "ok!" and len(attempts) == 2
    # garante que a chave vai no header x-goog-api-key e NUNCA na query string
    assert seen_headers[0][0] == {"x-goog-api-key": "fake-secret-key"}
    assert seen_headers[0][1] is None

    attempts.clear()

    def fake_post_400(url, headers=None, params=None, json=None, timeout=None):
        attempts.append(1)
        resp = MagicMock()
        resp.status_code = 400
        resp.headers = {}
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError("400 Bad Request", response=resp)
        return resp

    ai.reset_circuit_breaker()
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake-secret-key"}), \
         patch.object(security.get_http_session(), "post", side_effect=fake_post_400), \
         patch.object(ai.time, "sleep"):
        res2 = ai.generate_text("oi")
    assert res2 is None and len(attempts) == 1
    ai.reset_circuit_breaker()
    print("ai retry on 429 + header auth + fail-fast on 400 OK")


def test_ai_compose_daily_edition_validates_urls_cleanly():
    items = [
        UpdateItem(
            id="1", group="IVE", source="kpop_rss", kind="comeback",
            title="IVE anuncia mini-álbum", url="https://soompi.com/article/123",
            summary="Mini-álbum sai dia 29/12", source_name="Soompi", is_favorite=True,
        )
    ]
    # Note o link dentro de <a href="..."> com pontuação em volta — o bug antigo descartava isso!
    fake_html = (
        '🌙 <b>Sora • Edição da Noite</b> (11/12)\n\n'
        '💖 <b>Seus grupos</b>\n'
        '• <b>IVE</b> anunciou mini-álbum pro dia 29/12 (<a href="https://soompi.com/article/123">Soompi</a>).'
    )
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(ai, "generate_text", return_value=fake_html):
        out = ai.compose_daily_edition(items, period="noite", date_label="11/12")
    assert out is not None and "https://soompi.com/article/123" in out

    # se a IA realmente perder o link, deve retornar None pra cair no fallback
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(ai, "generate_text", return_value="🌙 Resumo sem o link"):
        out_missing = ai.compose_daily_edition(items, period="noite", date_label="11/12")
    assert out_missing is None
    print("ai.compose_daily_edition URL validation OK")


def test_kpop_radar_filters_boygroups_muted_and_promotes_favorites():
    now_struct = time.gmtime()
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Soompi</title>
      <item>
        <title>Stray Kids Announces World Tour</title>
        <link>https://soompi.com/skz</link>
        <description>Boy group tour dates announced.</description>
        <pubDate>{time.strftime('%a, %d %b %Y %H:%M:%S GMT', now_struct)}</pubDate>
      </item>
      <item>
        <title>IVE Drops Surprise Music Video For HEYA</title>
        <link>https://soompi.com/ive-heya</link>
        <description>IVE released their new MV today.</description>
        <pubDate>{time.strftime('%a, %d %b %Y %H:%M:%S GMT', now_struct)}</pubDate>
      </item>
      <item>
        <title>New Girl Group KiiiKiii Announces Debut Date</title>
        <link>https://soompi.com/kiiikiii</link>
        <description>Starship new girl group debuts next month.</description>
        <pubDate>{time.strftime('%a, %d %b %Y %H:%M:%S GMT', now_struct)}</pubDate>
      </item>
      <item>
        <title>MutedGG Releases Teaser</title>
        <link>https://soompi.com/mutedgg</link>
        <description>Teaser out now.</description>
        <pubDate>{time.strftime('%a, %d %b %Y %H:%M:%S GMT', now_struct)}</pubDate>
      </item>
    </channel></rss>""".encode("utf-8")

    fake_resp = MagicMock()
    fake_resp.content = rss_xml
    fake_resp.headers = {}
    fake_resp.url = "https://soompi.com/feed"
    fake_resp.iter_content.return_value = [rss_xml]
    fake_resp.raise_for_status.return_value = None

    feeds = [{"name": "Soompi", "source": "kpop_rss", "url": "https://soompi.com/feed", "max_entries": 10}]
    state = {}

    # 1ª execução: baseline silenciosa (Stray Kids já é descartado no pré-filtro determinístico -> 3 itens!)
    with patch.object(security.get_http_session(), "get", return_value=fake_resp):
        first = kpop_radar.check_kpop_radar(state, favorite_groups=[{"name": "IVE"}], muted_groups=["MutedGG"], feeds=feeds)
    assert first == []
    assert len(state["radar_seen"]) == 3

    # 2ª execução com itens novos (limpa radar_seen pra simular novidades pós-baseline)
    state["radar_seen"] = {"old:1": time.time()}
    curated_response = [
        {"index": 0, "keep": True, "group": "IVE", "kind": "mv", "urgent": True, "pt_summary": "Lançou o MV oficial de HEYA!", "duplicate_of": None},
        {"index": 1, "keep": True, "group": "KiiiKiii", "kind": "debut", "urgent": False, "pt_summary": "Novo girl group da Starship anunciou data de debut.", "duplicate_of": None},
        # mesmo que a IA marcasse keep=True pro silenciado, defesa em profundidade em Python bloqueia!
        {"index": 2, "keep": True, "group": "MutedGG", "kind": "teaser", "urgent": False, "pt_summary": "Soltou teaser.", "duplicate_of": None},
    ]

    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(security.get_http_session(), "get", return_value=fake_resp), \
         patch.object(kpop_radar, "curate_radar_items", return_value=curated_response):
        items = kpop_radar.check_kpop_radar(
            state,
            favorite_groups=[{"name": "IVE"}],
            muted_groups=["MutedGG"],
            feeds=feeds,
        )

    assert len(items) == 2
    by_group = {it.group: it for it in items}
    assert "Stray Kids" not in by_group
    assert "MutedGG" not in by_group
    assert by_group["IVE"].is_favorite is True and by_group["IVE"].urgent is True
    assert by_group["KiiiKiii"].is_favorite is False and by_group["KiiiKiii"].kind == "debut"

    # Sem IA: fallback conservador nunca deixa passar boy group aleatório
    state["radar_seen"] = {"old:1": time.time()}
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("GEMINI_API_KEY", None)
        with patch.object(security.get_http_session(), "get", return_value=fake_resp):
            fallback_items = kpop_radar.check_kpop_radar(
                state,
                favorite_groups=[{"name": "IVE"}],
                muted_groups=["MutedGG"],
                feeds=feeds,
            )
    titles = [it.title for it in fallback_items]
    assert not any("Stray Kids" in t for t in titles)
    assert any("IVE" in t for t in titles)
    print("kpop_radar (anti-boygroup + /mute + favorites + fallback) OK")


def test_youtube_classifies_videos_and_filters_agency_channel():
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def make_pl_item(vid, title, channel_title="STARSHIP"):
        return {
            "snippet": {
                "title": title,
                "channelTitle": channel_title,
                "publishedAt": now_iso,
                "resourceId": {"videoId": vid},
                "thumbnails": {"high": {"url": f"https://img/{vid}.jpg"}},
            }
        }

    class FakeYT:
        def __init__(self, playlist_items, video_details):
            self._pl = playlist_items
            self._det = video_details
            self.channels_calls = 0

        def channels(self):
            outer = self
            class C:
                def list(self, **kw):
                    outer.channels_calls += 1
                    m = MagicMock()
                    m.execute.return_value = {"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU_STARSHIP"}}}]}
                    return m
            return C()

        def playlistItems(self):
            outer = self
            class P:
                def list(self, **kw):
                    m = MagicMock()
                    m.execute.return_value = {"items": outer._pl}
                    return m
            return P()

        def videos(self):
            outer = self
            class V:
                def list(self, **kw):
                    m = MagicMock()
                    m.execute.return_value = {"items": outer._det}
                    return m
            return V()

    group = {"name": "IVE", "aliases": ["아이브"], "youtube_channel_ids": ["UC_STARSHIP"]}
    state = {}

    # 1º run: baseline
    yt1 = FakeYT([make_pl_item("v1", "IVE Old Video")], [])
    with patch.object(youtube, "_get_client", return_value=yt1):
        assert youtube.check_youtube(group, state) == []
    assert state["youtube_playlists"]["UC_STARSHIP"] == "UU_STARSHIP"

    # 2º run: inclui vídeo de outro grupo da agência (deve filtrar!), MV oficial, Short e Teaser
    pl2 = [
        make_pl_item("v5", "MONSTA X Official MV"),  # outro grupo no canal da agência -> ignorar!
        make_pl_item("v4", "IVE 'HEYA' Official MV"),
        make_pl_item("v3", "IVE #HEYA challenge"),
        make_pl_item("v2", "IVE 'HEYA' MV Teaser"),
        make_pl_item("v1", "IVE Old Video"),
    ]
    det2 = [
        {"id": "v5", "contentDetails": {"duration": "PT3M10S"}, "snippet": {"channelTitle": "STARSHIP"}},
        {"id": "v4", "contentDetails": {"duration": "PT3M25S"}, "snippet": {"channelTitle": "STARSHIP", "thumbnails": {"maxres": {"url": "https://img/v4_hd.jpg"}}}},
        {"id": "v3", "contentDetails": {"duration": "PT35S"}, "snippet": {"channelTitle": "STARSHIP"}},
        {"id": "v2", "contentDetails": {"duration": "PT25S"}, "snippet": {"channelTitle": "STARSHIP"}},
    ]
    # Note: v2 tem "Teaser" mas duração 25s -> short vs teaser; vamos dar 70s pro teaser pra testar os 3 tipos claramente
    det2[3]["contentDetails"]["duration"] = "PT1M10S"

    yt2 = FakeYT(pl2, det2)
    with patch.object(youtube, "_get_client", return_value=yt2):
        items = youtube.check_youtube(group, state)

    # channels().list NÃO foi chamado na 2ª execução graças ao cache de playlist!
    assert yt2.channels_calls == 0
    assert len(items) == 3
    by_id = {it.id: it for it in items}
    assert "youtube:v5" not in by_id  # boy group da mesma agência filtrado!
    assert by_id["youtube:v4"].kind == "mv" and by_id["youtube:v4"].urgent is True
    assert by_id["youtube:v4"].image_url == "https://img/v4_hd.jpg"
    assert by_id["youtube:v3"].kind == "short" and by_id["youtube:v3"].urgent is False
    assert by_id["youtube:v2"].kind == "teaser" and by_id["youtube:v2"].urgent is False
    print("youtube MV/Short/Teaser + agency filter + playlist cache OK")


def test_itunes_artwork_links_and_old_discography_protection():
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    group = {"name": "IVE", "itunes_artist_ids": ["1597"]}
    state = {"itunes": {"1597": "deleted_id_999"}}  # simula último álbum removido pela gravadora

    albums = [
        {
            "wrapperType": "collection",
            "collectionId": 1,
            "collectionName": "Old Album 2021",
            "collectionViewUrl": "https://music.apple.com/1",
            "releaseDate": "2021-12-01T00:00:00Z",
            "trackCount": 6,
        },
        {
            "wrapperType": "collection",
            "collectionId": 2,
            "collectionName": "Brand New EP",
            "collectionViewUrl": "https://music.apple.com/2",
            "artworkUrl100": "https://is1.mzstatic.com/100x100bb.jpg",
            "releaseDate": now_iso,
            "trackCount": 5,
        },
    ]
    fake_resp = MagicMock()
    fake_resp.raise_for_status.return_value = None
    fake_resp.json.return_value = {"results": [{"wrapperType": "artist"}] + albums}

    with patch.object(security.get_http_session(), "get", return_value=fake_resp):
        items = itunes.check_itunes(group, state)

    assert len(items) == 1
    assert items[0].title == "Brand New EP"
    assert items[0].urgent is True
    assert items[0].image_url == "https://is1.mzstatic.com/600x600bb.jpg"
    assert "spotify" in items[0].extra_links and "youtube_music" in items[0].extra_links
    print("itunes artwork + Spotify links + old-discography protection OK")


def test_google_news_batched_curation_and_seen_window():
    now_struct = time.gmtime()
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Google News</title>
      <item>
        <title>IVE announces concert in Seoul - Portal A</title>
        <link>https://news.google.com/a1</link>
        <description>IVE will perform two nights in Seoul.</description>
        <pubDate>{time.strftime('%a, %d %b %Y %H:%M:%S GMT', now_struct)}</pubDate>
      </item>
      <item>
        <title>IVE confirma show em Seul - Portal B</title>
        <link>https://news.google.com/b2</link>
        <description>Turnê passa por Seul.</description>
        <pubDate>{time.strftime('%a, %d %b %Y %H:%M:%S GMT', now_struct)}</pubDate>
      </item>
    </channel></rss>""".encode("utf-8")

    fake_resp = MagicMock()
    fake_resp.content = rss_xml
    fake_resp.headers = {}
    fake_resp.url = "https://news.google.com/rss/search?q=IVE"
    fake_resp.iter_content.return_value = [rss_xml]
    fake_resp.raise_for_status.return_value = None

    group = {"name": "IVE", "google_news_query": "IVE kpop"}
    state = {"google_news": {"IVE": ["https://news.google.com/old"]}}

    curated = [
        {"index": 0, "keep": True, "kind": "news", "urgent": False, "pt_summary": "Confirmou dois shows em Seul.", "duplicate_of": None},
        {"index": 1, "keep": False, "kind": "news", "urgent": False, "pt_summary": "", "duplicate_of": 0},
    ]

    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(security.get_http_session(), "get", return_value=fake_resp), \
         patch.object(google_news, "curate_favorite_news", return_value=curated) as mock_curate:
        items = google_news.check_google_news(group, state)

    # apenas 1 chamada de IA em lote pro grupo inteiro!
    assert mock_curate.call_count == 1
    assert len(items) == 1
    assert items[0].summary == "Confirmou dois shows em Seul."
    assert items[0].extra_sources_count == 1
    print("google_news batched curation + duplicate count OK")


def test_melon_cache_empty_guard_cooldown_and_milestones():
    melon.clear_chart_cache()

    def make_html(rows):
        parts = []
        for sid, rank, aid, title in rows:
            parts.append(
                f'<tr data-song-no="{sid}"><span class="rank ">{rank}</span>'
                f'<a href="/artist/detail.htm?artistId={aid}">A</a>'
                f'<a title="{title} 재생">{title}</a></tr>'
            )
        return "".join(parts)

    # 1) HTML vazio / layout quebrado deve lançar RuntimeError (pro source_health detectar!)
    bad_resp = MagicMock()
    bad_resp.text = "<html>layout mudou</html>"
    bad_resp.raise_for_status.return_value = None
    with patch.object(security.get_http_session(), "get", return_value=bad_resp):
        try:
            melon.check_melon({"name": "IVE", "melon_artist_id": "100"}, {})
            assert False, "deveria lançar RuntimeError"
        except RuntimeError:
            pass

    # 2) Cache por execução: 2 grupos fazem apenas 1 request HTTP!
    melon.clear_chart_cache()
    html_v1 = make_html([("1001", 50, "100", "HEYA"), ("2002", 20, "200", "Supernova")])
    resp1 = MagicMock()
    resp1.text = html_v1
    resp1.raise_for_status.return_value = None
    state = {}

    with patch.object(security.get_http_session(), "get", return_value=resp1) as mock_get:
        assert melon.check_melon({"name": "IVE", "melon_artist_id": "100"}, state) == []
        assert melon.check_melon({"name": "aespa", "melon_artist_id": "200"}, state) == []
        assert mock_get.call_count == 1

    # 3) Oscilação #100 -> sai -> volta em #99 no mesmo dia: cooldown impede spam!
    melon.clear_chart_cache()
    resp_empty_artist = MagicMock()
    resp_empty_artist.text = make_html([("2002", 20, "200", "Supernova")])
    resp_empty_artist.raise_for_status.return_value = None
    with patch.object(security.get_http_session(), "get", return_value=resp_empty_artist):
        assert melon.check_melon({"name": "IVE", "melon_artist_id": "100"}, state) == []

    melon.clear_chart_cache()
    resp_reenter = MagicMock()
    resp_reenter.text = make_html([("1001", 99, "100", "HEYA")])
    resp_reenter.raise_for_status.return_value = None
    with patch.object(security.get_http_session(), "get", return_value=resp_reenter):
        assert melon.check_melon({"name": "IVE", "melon_artist_id": "100"}, state) == []

    # 4) Marco: 1001 sobe pro Top 10 (#7) -> notifica!
    melon.clear_chart_cache()
    resp_top10 = MagicMock()
    resp_top10.text = make_html([("1001", 7, "100", "HEYA")])
    resp_top10.raise_for_status.return_value = None
    with patch.object(security.get_http_session(), "get", return_value=resp_top10):
        milestone_items = melon.check_melon({"name": "IVE", "melon_artist_id": "100"}, state)
    assert len(milestone_items) == 1 and "Top 10" in milestone_items[0].summary
    print("melon cache + empty HTML guard + cooldown + Top 10 milestone OK")


def test_main_daily_edition_slots_and_instant_alerts(tmp_path):
    state_file = os.path.join(tmp_path, "seen.json")
    sent_texts = []
    sent_photos = []

    mv_item = UpdateItem(
        id="radar:mv1", group="IVE", source="kpop_rss", kind="mv",
        title="HEYA MV", url="https://youtu.be/heya", image_url="https://i.ytimg.com/vi/heya/hqdefault.jpg",
        urgent=True, is_favorite=False,
    )
    news_item = UpdateItem(
        id="radar:news1", group="ILLIT", source="kpop_rss", kind="comeback",
        title="ILLIT anuncia comeback", url="https://soompi.com/illit",
        summary="Novo mini-álbum sai em janeiro", urgent=False, is_favorite=False,
    )

    # 10:00 BRT -> envia MV na hora (plantão) e guarda notícia na fila da Edição do Almoço!
    dt_10h = datetime(2026, 12, 11, 10, 0, tzinfo=BRT)
    with patch.object(main_mod, "load_state", side_effect=lambda: load_state(state_file)), \
         patch.object(main_mod, "save_state", side_effect=lambda s: save_state(s, state_file)), \
         patch.object(main_mod, "process_telegram_commands"), \
         patch.object(main_mod, "load_all_config", return_value=([], [], dict(config.DEFAULT_SETTINGS))), \
         patch.object(main_mod, "check_kpop_radar", return_value=[mv_item, news_item]), \
         patch.object(main_mod, "send_telegram_photo", side_effect=lambda u, c, **kw: sent_photos.append((u, c)) or True), \
         patch.object(main_mod, "send_telegram_message", side_effect=lambda t, **kw: sent_texts.append(t) or True):
        main_mod.main(now_dt=dt_10h)

    assert len(sent_photos) == 1 and "MV novo" in sent_photos[0][1]
    assert len(sent_texts) == 0  # notícia aguardando 12h!
    st = load_state(state_file)
    assert len(st["pending_edition"]) == 1

    # 12:15 BRT -> hora da Edição do Almoço! Envia e esvazia a fila.
    dt_12h = datetime(2026, 12, 11, 12, 15, tzinfo=BRT)
    with patch.object(main_mod, "load_state", side_effect=lambda: load_state(state_file)), \
         patch.object(main_mod, "save_state", side_effect=lambda s: save_state(s, state_file)), \
         patch.object(main_mod, "process_telegram_commands"), \
         patch.object(main_mod, "load_all_config", return_value=([], [], dict(config.DEFAULT_SETTINGS))), \
         patch.object(main_mod, "check_kpop_radar", return_value=[]), \
         patch.object(main_mod, "compose_daily_edition", return_value=None), \
         patch.object(main_mod, "send_telegram_message", side_effect=lambda t, **kw: sent_texts.append(t) or True):
        main_mod.main(now_dt=dt_12h)

    assert len(sent_texts) == 1 and "Edição do Almoço" in sent_texts[0]
    assert "ILLIT" in sent_texts[0]
    st2 = load_state(state_file)
    assert st2["pending_edition"] == []
    assert st2["last_edition_slot"] == "2026-12-11:almoco"

    # 13:00 BRT com notícia nova -> NÃO reenvia edição do almoço, guarda pra noite (20h)!
    news_night = UpdateItem(
        id="radar:news2", group="aespa", source="kpop_rss", kind="news",
        title="aespa anuncia show", url="https://soompi.com/aespa",
        summary="Show confirmado no Brasil", urgent=False,
    )
    dt_13h = datetime(2026, 12, 11, 13, 0, tzinfo=BRT)
    with patch.object(main_mod, "load_state", side_effect=lambda: load_state(state_file)), \
         patch.object(main_mod, "save_state", side_effect=lambda s: save_state(s, state_file)), \
         patch.object(main_mod, "process_telegram_commands"), \
         patch.object(main_mod, "load_all_config", return_value=([], [], dict(config.DEFAULT_SETTINGS))), \
         patch.object(main_mod, "check_kpop_radar", return_value=[news_night]), \
         patch.object(main_mod, "send_telegram_message", side_effect=lambda t, **kw: sent_texts.append(t) or True):
        main_mod.main(now_dt=dt_13h)

    assert len(sent_texts) == 1  # ainda só a edição do almoço

    # 20:05 BRT de sexta-feira -> envia Edição da Noite + check-in semanal de mood!
    dt_20h = datetime(2026, 12, 11, 20, 5, tzinfo=BRT)
    with patch.object(main_mod, "load_state", side_effect=lambda: load_state(state_file)), \
         patch.object(main_mod, "save_state", side_effect=lambda s: save_state(s, state_file)), \
         patch.object(main_mod, "process_telegram_commands"), \
         patch.object(main_mod, "load_all_config", return_value=([], [], dict(config.DEFAULT_SETTINGS))), \
         patch.object(main_mod, "check_kpop_radar", return_value=[]), \
         patch.object(main_mod, "fetch_fresh_selcas", return_value=[]), \
         patch.object(main_mod, "compose_daily_edition", return_value=None), \
         patch.object(main_mod, "send_telegram_message", side_effect=lambda t, **kw: sent_texts.append(t) or True):
        main_mod.main(now_dt=dt_20h)

    # 20:05 BRT de sexta-feira -> envia Edição da Noite + check-in semanal de mood!
    assert any("Edição da Noite" in t and "aespa" in t for t in sent_texts)
    assert any("seleção musical da semana" in t for t in sent_texts)
    print("main Daily Edition (12h/20h BRT) + Instant MV alert + Friday mood check-in OK")


def test_main_source_health_alerts_after_3_failures(tmp_path):
    state_file = os.path.join(tmp_path, "seen.json")
    sent_alerts = []

    def always_fails(*args, **kwargs):
        raise RuntimeError("boom radar")

    for i in range(3):
        with patch.object(main_mod, "load_state", side_effect=lambda: load_state(state_file)), \
             patch.object(main_mod, "save_state", side_effect=lambda s: save_state(s, state_file)), \
             patch.object(main_mod, "process_telegram_commands"), \
             patch.object(main_mod, "load_all_config", return_value=([], [], dict(config.DEFAULT_SETTINGS))), \
             patch.object(main_mod, "check_kpop_radar", side_effect=always_fails), \
             patch.object(main_mod, "send_telegram_message", side_effect=lambda t, **kw: sent_alerts.append(t) or True):
            main_mod.main(now_dt=datetime(2026, 12, 11, 10, 0, tzinfo=BRT))

    assert len(sent_alerts) == 1 and "Radar de Girl Groups" in sent_alerts[0]
    print("main source_health alert after 3 failures OK")


def test_telegram_commands_mute_fav_edicao_and_free_chat(tmp_path):
    bot_yaml = os.path.join(tmp_path, "groups_bot.yaml")
    curated_yaml = os.path.join(tmp_path, "groups.yaml")
    with open(curated_yaml, "w", encoding="utf-8") as f:
        yaml.safe_dump({"groups": [], "muted_groups": []}, f)

    with patch.object(telegram_commands, "GROUPS_BOT_PATH", bot_yaml), \
         patch.object(telegram_commands, "CURATED_GROUPS_PATH", curated_yaml), \
         patch.object(telegram_commands, "load_all_config", side_effect=lambda: config.load_all_config(curated_yaml, bot_yaml)), \
         patch.object(telegram_commands, "load_config", side_effect=lambda: config.load_config(curated_yaml, bot_yaml)), \
         patch.object(telegram_commands, "load_muted_groups", side_effect=lambda: config.load_muted_groups(curated_yaml, bot_yaml)), \
         patch.object(telegram_commands, "load_settings", side_effect=lambda: config.load_settings(curated_yaml, bot_yaml)), \
         patch.object(telegram_commands, "find_channel_id", return_value="UC123"), \
         patch.object(telegram_commands, "find_artist_id", return_value="456"):

        r_mute = telegram_commands._dispatch_command("/mute Babymonster")
        assert "Silenciei" in r_mute and "Babymonster" in r_mute

        r_muted = telegram_commands._dispatch_command("/muted")
        assert "Babymonster" in r_muted

        r_unmute = telegram_commands._dispatch_command("/unmute Babymonster")
        assert "voltou" in r_unmute

        r_fav = telegram_commands._dispatch_command("/fav IVE")
        assert "IVE" in r_fav and "favoritos" in r_fav

        r_list = telegram_commands._dispatch_command("/listgroups")
        assert "IVE" in r_list and "Radar Geral" in r_list

        # /edicao flush imediato
        st = {
            "pending_edition": [
                UpdateItem(
                    id="x1", group="IVE", source="kpop_rss", kind="news",
                    title="IVE noticia", url="https://soompi.com/1", summary="Resumo teste",
                ).to_dict()
            ],
            "activity_log": [{"ts": time.time(), "group": "IVE", "brief": "IVE anunciou mini-álbum."}],
        }
        with patch.object(telegram_commands, "compose_daily_edition", return_value=None):
            r_ed = telegram_commands._dispatch_command("/edicao", state=st)
        assert "Resumo teste" in r_ed
        assert st["pending_edition"] == []

        # conversa livre (sem /ask!) com memória multi-turn via Sora Agêntica
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
             patch.object(telegram_commands, "run_sora_agent", return_value="A <b>IVE</b> anunciou mini-álbum!"):
            r_chat = telegram_commands._dispatch_command("o que rolou com o IVE?", state=st, allow_free_chat=True)
        assert "IVE" in r_chat
        assert len(st.get("chat_history") or []) == 2

    print("telegram commands (/mute, /unmute, /muted, /fav, /edicao, free chat) OK")


def test_process_webhook_update_free_chat_and_ignores_other_chat(tmp_path):
    state_file = os.path.join(tmp_path, "seen.json")
    save_state({"activity_log": [{"ts": time.time(), "group": "IVE", "brief": "IVE soltou MV novo"}]}, state_file)
    sent = []

    update_ok = {"message": {"chat": {"id": 999}, "text": "/help"}}
    with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "999", "TELEGRAM_UPDATE_JSON": json.dumps(update_ok)}), \
         patch.object(process_webhook_update, "load_state", side_effect=lambda: load_state(state_file)), \
         patch.object(process_webhook_update, "save_state", side_effect=lambda s: save_state(s, state_file)), \
         patch.object(process_webhook_update, "send_telegram_message", side_effect=lambda t, **kw: sent.append(t) or True):
        process_webhook_update.main()
    assert len(sent) == 1 and "Sora" in sent[0]

    sent.clear()
    update_other = {"message": {"chat": {"id": 111}, "text": "/help"}}
    with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "999", "TELEGRAM_UPDATE_JSON": json.dumps(update_other)}), \
         patch.object(process_webhook_update, "send_telegram_message", side_effect=lambda t, **kw: sent.append(t) or True):
        process_webhook_update.main()
    assert sent == []
    print("process_webhook_update OK")


def test_weekly_digest_editorial_and_fallback(tmp_path):
    state_file = os.path.join(tmp_path, "seen.json")
    now = time.time()
    save_state(
        {
            "weekly_counts": {"IVE": {"check_youtube": 2}},
            "activity_log": [
                {"ts": now - 3600, "group": "IVE", "kind": "mv", "brief": "IVE lançou MV de HEYA", "url": "https://youtu.be/1"}
            ],
        },
        state_file,
    )

    sent = []
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(weekly_digest, "load_state", side_effect=lambda: load_state(state_file)), \
         patch.object(weekly_digest, "save_state", side_effect=lambda s: save_state(s, state_file)), \
         patch.object(weekly_digest, "compose_weekly_edition", return_value="🗞️ <b>Sora • Resumo da Semana</b>\nIVE brilhou!"), \
         patch.object(weekly_digest, "send_telegram_message", side_effect=lambda t, **kw: sent.append(t) or True):
        weekly_digest.main()

    assert len(sent) == 1 and "IVE brilhou!" in sent[0]
    assert load_state(state_file)["weekly_counts"] == {}

    # fallback HTML sem IA
    fb = weekly_digest.build_digest_fallback(
        {"IVE": {"check_youtube": 2}},
        [{"group": "IVE", "kind": "mv", "brief": "IVE lançou MV", "url": "https://youtu.be/1"}],
    )
    assert "Pra colocar na playlist" in fb and "https://youtu.be/1" in fb
    print("weekly_digest (editorial + HTML fallback) OK")


def test_security_redaction_url_validation_html_sanitizer_and_limits():
    # 1) Redação de segredos em logs/erros
    with patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaSySuperSecret123", "TELEGRAM_BOT_TOKEN": "123456:ABC-DEF_xyz"}):
        raw_err = "Erro em https://api.telegram.org/bot123456:ABC-DEF_xyz/sendMessage?key=AIzaSySuperSecret123"
        redacted = security.redact_secrets(raw_err)
        assert "123456:ABC-DEF_xyz" not in redacted
        assert "AIzaSySuperSecret123" not in redacted
        assert "[REDACTED]" in redacted

    # 2) Validação estrita de URLs (SSRF / esquemas perigosos)
    assert security.is_safe_http_url("https://soompi.com/article/1")
    assert not security.is_safe_http_url("javascript:alert(1)")
    assert not security.is_safe_http_url("tg://resolve?domain=evil")
    assert not security.is_safe_http_url("http://169.254.169.254/latest/meta-data/")
    assert not security.is_safe_http_url("http://127.0.0.1:8080/admin")
    assert not security.is_safe_http_url("http://localhost/secret")
    assert not security.is_safe_http_url("http://10.0.0.1/internal")

    # 3) Sanitizador estrito de HTML bloqueia tags não permitidas e links injetados via prompt injection
    injected = (
        '<b>IVE</b> anunciou comeback (<a href="https://soompi.com/ok">Soompi</a>) '
        '<a href="https://phishing.evil/login">Clique aqui</a> '
        '<script>alert(1)</script><img src="https://evil.com/x.png">'
    )
    cleaned = security.sanitize_telegram_html_strict(injected, allowed_urls={"https://soompi.com/ok"})
    assert '<a href="https://soompi.com/ok">Soompi</a>' in cleaned
    assert "phishing.evil" not in cleaned
    assert "<script>" not in cleaned and "<img" not in cleaned
    assert "Clique aqui" in cleaned  # preserva texto inofensivo, remove o link malicioso

    # 4) Limite de tamanho em fetch_bounded_bytes
    huge_resp = MagicMock()
    huge_resp.status_code = 200
    huge_resp.url = "https://soompi.com/feed"
    huge_resp.headers = {"Content-Length": "99999999"}
    huge_resp.raise_for_status.return_value = None
    with patch.object(security.get_http_session(), "get", return_value=huge_resp):
        try:
            security.fetch_bounded_bytes("https://soompi.com/feed", max_bytes=1024)
            assert False, "deveria rejeitar resposta maior que max_bytes"
        except ValueError:
            pass

    # 5) Validação de nome de grupo e rate limit do chat livre
    assert security.sanitize_group_name("IVE") == "IVE"
    assert security.sanitize_group_name("A" * 120) is None
    assert security.sanitize_group_name("   \n\t  ") is None

    st = {"activity_log": [{"ts": time.time(), "group": "IVE", "brief": "IVE anunciou álbum"}]}
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(telegram_commands, "run_sora_agent", return_value="Resposta ok"):
        for _ in range(telegram_commands.FREE_CHAT_MAX_CALLS):
            r = telegram_commands._ask("oi?", state=st)
            assert r == "Resposta ok"
        r_limited = telegram_commands._ask("mais uma?", state=st)
        assert "espera uns minutinhos" in r_limited

    # 6) Webhook tolera JSON malformado ou não-dict sem quebrar
    with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "999", "TELEGRAM_UPDATE_JSON": "{invalido"}):
        process_webhook_update.main()
    with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "999", "TELEGRAM_UPDATE_JSON": "[1, 2, 3]"}):
        process_webhook_update.main()

    print("security (redaction + URL SSRF + HTML/prompt injection + bounded fetch + rate limit) OK")


def test_performance_etag_circuit_breaker_chunking_and_webhook_skip(tmp_path):
    # 1) ETag / 304 Not Modified evita download/parse repetido
    http_cache = {}
    resp_200 = MagicMock()
    resp_200.status_code = 200
    resp_200.url = "https://soompi.com/feed"
    resp_200.headers = {"ETag": '"v1"', "Last-Modified": "Fri, 11 Dec 2026 10:00:00 GMT"}
    resp_200.iter_content.return_value = [b"<rss></rss>"]
    resp_200.raise_for_status.return_value = None

    with patch.object(security.get_http_session(), "get", return_value=resp_200):
        data = security.fetch_bounded_bytes("https://soompi.com/feed", http_cache=http_cache)
    assert data == b"<rss></rss>"
    assert http_cache["https://soompi.com/feed"]["etag"] == '"v1"'

    seen_req_headers = {}

    def fake_get_304(url, headers=None, **kw):
        seen_req_headers.update(headers or {})
        r = MagicMock()
        r.status_code = 304
        return r

    with patch.object(security.get_http_session(), "get", side_effect=fake_get_304):
        data304 = security.fetch_bounded_bytes("https://soompi.com/feed", http_cache=http_cache)
    assert data304 is None
    assert seen_req_headers.get("If-None-Match") == '"v1"'

    # 2) Circuit breaker do Gemini abre após 2 falhas consecutivas e pula a 3ª sem rede
    ai.reset_circuit_breaker()
    net_calls = []

    def always_timeout(*args, **kwargs):
        net_calls.append(1)
        raise requests.exceptions.Timeout("timeout")

    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(security.get_http_session(), "post", side_effect=always_timeout), \
         patch.object(ai.time, "sleep"):
        assert ai.generate_text("p1") is None
        assert ai.generate_text("p2") is None
        calls_before_3rd = len(net_calls)
        assert ai.generate_text("p3") is None  # circuit breaker aberto -> 0 chamadas de rede!
        assert len(net_calls) == calls_before_3rd
    ai.reset_circuit_breaker()

    # 3) Chunking em kpop_radar divide 25 candidatos distintos em 2 lotes (20 + 5)
    now_struct = time.gmtime()
    topics = [
        "IVE announces Seoul encore", "aespa drops Whiplash remix", "TWICE reveals Japan stadium",
        "LE SSERAFIM performs at festival", "ILLIT unveils concept photos", "NewJeans shares winter playlist",
        "STAYC teases spring single", "NMIXX releases acoustic stage", "Red Velvet marks anniversary",
        "ITZY confirms world tour stop", "fromis_9 launches variety show", "KISS OF LIFE wins rookie trophy",
        "tripleS reveals new sub-unit", "ARTMS drops Moonshot teaser", "OH MY GIRL schedules fanmeeting",
        "Kep1er shares recording behind", "VIVIZ hits streaming milestone", "WJSN member releases OST",
        "Dreamcatcher announces Europe leg", "Billlie unveils tracklist video", "FIFTY FIFTY drops dance practice",
        "BABYMONSTER premieres live clip", "MEOVV performs on music show", "UNIS shares debut documentary",
        "Hearts2Hearts reveals showcase date",
    ]
    items_xml = "\n".join(
        f"<item><title>{t}</title><link>https://soompi.com/n/{i}</link>"
        f"<pubDate>{time.strftime('%a, %d %b %Y %H:%M:%S GMT', now_struct)}</pubDate></item>"
        for i, t in enumerate(topics)
    )
    rss_25 = f'<?xml version="1.0"?><rss version="2.0"><channel>{items_xml}</channel></rss>'.encode("utf-8")
    r25 = MagicMock()
    r25.status_code = 200
    r25.url = "https://soompi.com/feed"
    r25.headers = {}
    r25.iter_content.return_value = [rss_25]
    r25.raise_for_status.return_value = None

    chunk_sizes = []

    def fake_curate(chunk, **kw):
        chunk_sizes.append(len(chunk))
        return []

    st_chunk = {"radar_seen": {"old": time.time()}}
    feeds = [{"name": "Soompi", "source": "kpop_rss", "url": "https://soompi.com/feed", "max_entries": 30}]
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(security.get_http_session(), "get", return_value=r25), \
         patch.object(kpop_radar, "curate_radar_items", side_effect=fake_curate):
        kpop_radar.check_kpop_radar(st_chunk, feeds=feeds)
    assert chunk_sizes == [20, 5]

    # 4) USE_TELEGRAM_WEBHOOK=true pula polling getUpdates no main()
    state_file = os.path.join(tmp_path, "seen_wh.json")
    with patch.dict(os.environ, {"USE_TELEGRAM_WEBHOOK": "true"}), \
         patch.object(main_mod, "load_state", side_effect=lambda: load_state(state_file)), \
         patch.object(main_mod, "save_state", side_effect=lambda s: save_state(s, state_file)), \
         patch.object(main_mod, "load_all_config", return_value=([], [], dict(config.DEFAULT_SETTINGS))), \
         patch.object(main_mod, "check_kpop_radar", return_value=[]), \
         patch.object(main_mod, "process_telegram_commands") as mock_poll:
        main_mod.main(now_dt=datetime(2026, 12, 11, 10, 0, tzinfo=BRT))
    assert mock_poll.call_count == 0

    print("performance (ETag/304 + Gemini circuit breaker + chunking 20 + webhook skip) OK")


def test_end_to_end_ampersand_urls_legacy_state_and_late_mute(tmp_path):
    # 1) URL com '&' (comum em Google News e iTunes) não deve ser descartada por compose_daily_edition!
    amp_url = "https://news.google.com/rss/articles/abc?oc=5&hl=pt-BR&gl=BR"
    amp_item = UpdateItem(
        id="g1", group="IVE", source="google_news", kind="news",
        title="IVE no Brasil", url=amp_url, summary="Show confirmado em SP",
        source_name="G1", is_favorite=True,
    )
    fake_ai_html = (
        '🌙 <b>Sora • Edição da Noite</b> (11/12)\n\n'
        f'• <b>IVE</b> confirmou show em SP (<a href="{amp_url}">G1</a>).'
    )
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(ai, "generate_text", return_value=fake_ai_html):
        out = ai.compose_daily_edition([amp_item], period="noite", date_label="11/12")
    assert out is not None and "&amp;hl=pt-BR" in out

    # 2) Migração transparente de state/seen.json legado (4 meses atrás: strings em youtube/itunes, lista em melon, activity_log sem brief/kind)
    legacy_state_file = os.path.join(tmp_path, "legacy_seen.json")
    now = time.time()
    save_state(
        {
            "youtube": {"UC_OLD": "vid_old_1"},
            "itunes": {"1597": "col_old_1"},
            "melon": {"3055146": ["999111"]},
            "google_news": {"IVE": ["https://news.google.com/old"]},
            "activity_log": [{"ts": now - 3600, "group": "IVE", "text": "*IVE* postou no YouTube:\nOld\nhttps://youtu.be/old"}],
            "weekly_counts": {"IVE": {"check_youtube": 1}},
            "pending_edition": [
                UpdateItem(
                    id="p1", group="GrupoSilenciadoDepois", source="kpop_rss", kind="news",
                    title="Algo", url="https://soompi.com/sil", summary="Notícia antiga",
                ).to_dict(),
                UpdateItem(
                    id="p2", group="IVE", source="kpop_rss", kind="news",
                    title="IVE noticia", url="https://soompi.com/ive", summary="IVE novidades",
                ).to_dict(),
            ],
        },
        legacy_state_file,
    )

    # 3) /mute tardio filtra até itens que já estavam na fila pending_edition!
    sent_editions = []
    with patch.object(main_mod, "load_state", side_effect=lambda: load_state(legacy_state_file)), \
         patch.object(main_mod, "save_state", side_effect=lambda s: save_state(s, legacy_state_file)), \
         patch.object(main_mod, "process_telegram_commands"), \
         patch.object(main_mod, "load_all_config", return_value=([], ["GrupoSilenciadoDepois"], dict(config.DEFAULT_SETTINGS))), \
         patch.object(main_mod, "check_kpop_radar", return_value=[]), \
         patch.object(main_mod, "fetch_fresh_selcas", return_value=[]), \
         patch.object(main_mod, "compose_daily_edition", return_value=None), \
         patch.object(main_mod, "send_telegram_message", side_effect=lambda t, **kw: sent_editions.append(t) or True):
        main_mod.main(now_dt=datetime(2026, 12, 10, 20, 5, tzinfo=BRT))

    assert len(sent_editions) == 1
    assert "IVE novidades" in sent_editions[0]
    assert "GrupoSilenciadoDepois" not in sent_editions[0]

    # 4) Weekly digest funciona sem erro sobre activity_log misto (legado + novo)
    sent_weekly = []
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("GEMINI_API_KEY", None)
        with patch.object(weekly_digest, "load_state", side_effect=lambda: load_state(legacy_state_file)), \
             patch.object(weekly_digest, "save_state", side_effect=lambda s: save_state(s, legacy_state_file)), \
             patch.object(weekly_digest, "send_telegram_message", side_effect=lambda t, **kw: sent_weekly.append(t) or True):
            weekly_digest.main()
    assert len(sent_weekly) == 1 and "Resumo da Semana" in sent_weekly[0]

    print("end-to-end (ampersand URLs + legacy state migration + late /mute filter + weekly digest) OK")


    # 2) Execução com 15 itens acumulados: limita a 5 no almoço (sem blocão!) + botões
    big_queue = [
        UpdateItem(
            id=f"q{i}", group="IVE", source="kpop_rss", kind="news",
            title=f"Notícia distinta {i}", url=f"https://soompi.com/q/{i}",
            summary=f"Resumo interessante número {i}",
        )
        for i in range(15)
    ]
    fb_capped = telegram_notify.format_edition_fallback(big_queue, period="almoco", date_label="22/12", max_items=5)
    assert fb_capped.count("\n• ") == 5


def test_sora_v3_strict_gg_filter_mood_playlist_columns_and_callbacks(tmp_path):
    # 1) Filtro rígido anti-boygroup e anti-fofoca-tosca (Stray Kids NUNCA mais!)
    assert gg_filter.is_boy_group_name("Stray Kids")
    assert gg_filter.is_boy_group_name("BTS")
    assert gg_filter.is_boy_group_name("SEVENTEEN")
    assert gg_filter.is_boy_group_name("NCT DREAM")
    assert not gg_filter.is_boy_group_name("IVE")
    assert not gg_filter.is_boy_group_name("KiiiKiii")

    assert gg_filter.should_reject_item("", "Stray Kids announces stadium tour")
    assert gg_filter.should_reject_item("Stray Kids", "New album out now")
    assert gg_filter.should_reject_item("IVE", "Netizens criticize IVE airport fashion look")
    assert gg_filter.should_reject_item("aespa", "December Girl Group Brand Reputation Rankings")
    assert not gg_filter.should_reject_item("IVE", "IVE announces new mini album SWITCH")

    # 2) Playlist por mood filtra boy group alucinado e gera links Spotify + YT Music
    fake_playlist_json = {
        "title": "Noite Synthwave GG",
        "intro": "Separei umas joias perfeitas pra essa vibe!",
        "tracks": [
            {"group": "Stray Kids", "song": "God's Menu", "why": "Alucinação que deve ser barrada"},
            {"group": "Dreamcatcher", "song": "Fairytale", "why": "Vocais intensos e atmosfera épica"},
            {"group": "Red Velvet", "song": "Automatic", "why": "R&B noturno impecável"},
        ],
        "outro": "Me conta qual você curtiu mais!",
    }
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(ai, "generate_json", return_value=fake_playlist_json):
        pl_html, rec_tracks = ai.generate_mood_playlist(
            "synthwave noturno com vocais fortes",
            recent_tracks=["Red Velvet — Automatic"],
        )
    assert "Stray Kids" not in pl_html
    assert "Automatic" not in pl_html  # já recomendada recentemente -> não repete!
    assert "Dreamcatcher" in pl_html
    assert rec_tracks == ["Dreamcatcher — Fairytale"]
    assert "open.spotify.com/search/" in pl_html and "music.youtube.com/search?q=" in pl_html

    # 3) Fluxo interativo de callback_query: mood:custom -> próxima mensagem gera playlist + salva taste_profile!
    st = {}
    reply_custom, _ = telegram_commands.handle_callback_query("mood:custom", state=st)
    assert "descreve" in reply_custom.lower()
    assert st["pending_input"] == "playlist_description"

    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(telegram_commands, "load_all_config", return_value=([], [], dict(config.DEFAULT_SETTINGS))), \
         patch.object(telegram_commands, "generate_mood_playlist", return_value="🎧 <b>Playlist custom</b>"):
        reply_pl, markup_pl = telegram_commands._dispatch_command_with_markup(
            "quero músicas tipo Dreamcatcher com synthwave noturno",
            state=st,
            allow_free_chat=True,
        )
    assert "Playlist custom" in reply_pl
    assert markup_pl is not None
    assert "pending_input" not in st
    assert len(st.get("taste_profile") or []) == 1

    # 4) Webhook processa callback_query corretamente (e chama answerCallbackQuery)
    state_file = os.path.join(tmp_path, "cb_seen.json")
    save_state({}, state_file)
    cb_update = {
        "callback_query": {
            "id": "cb_123",
            "data": "action:coluna",
            "message": {"chat": {"id": 999}},
        }
    }
    sent_cb = []
    with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "999", "GEMINI_API_KEY": "fake", "TELEGRAM_UPDATE_JSON": json.dumps(cb_update)}), \
         patch.object(process_webhook_update, "load_state", side_effect=lambda: load_state(state_file)), \
         patch.object(process_webhook_update, "save_state", side_effect=lambda s: save_state(s, state_file)), \
         patch.object(process_webhook_update, "answer_callback_query") as mock_ans, \
         patch.object(telegram_commands, "load_all_config", return_value=([], [], dict(config.DEFAULT_SETTINGS))), \
         patch.object(telegram_commands, "generate_kpop_column", return_value="🎙️ <b>Coluna da Sora • A força das b-sides</b>\nTexto incrível!"), \
         patch.object(process_webhook_update, "send_telegram_message", side_effect=lambda t, **kw: sent_cb.append(t) or True):
        process_webhook_update.main()
    assert mock_ans.call_count == 1
    assert len(sent_cb) == 1 and "Coluna da Sora" in sent_cb[0]

    # 5) Check-in semanal de mood (sexta 17h BRT) + pílula editorial da noite (20h BRT)
    friday_17h = datetime(2026, 12, 18, 17, 5, tzinfo=BRT)  # sexta-feira!
    st_sched = {}
    sent_sched = []
    with patch.object(main_mod, "send_telegram_message", side_effect=lambda t, **kw: sent_sched.append((t, kw.get("reply_markup"))) or True):
        assert main_mod._maybe_send_weekly_mood_checkin(st_sched, config.DEFAULT_SETTINGS, friday_17h) is True
        # não repete na mesma semana
        assert main_mod._maybe_send_weekly_mood_checkin(st_sched, config.DEFAULT_SETTINGS, friday_17h) is False
    assert len(sent_sched) == 1 and "seleção musical da semana" in sent_sched[0][0]
    assert sent_sched[0][1] is not None

    # Pílula editorial da noite: rotação de 3 formatos (dia % 3: 0=coluna, 1=curiosidade, 2=raio-x de faixa)
    day_col = datetime(2026, 12, 21, 20, 0, tzinfo=BRT)  # 21 % 3 == 0 -> coluna
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(main_mod, "generate_kpop_column", return_value="🎙️ <b>Coluna</b>") as mock_col, \
         patch.object(main_mod, "send_telegram_message", return_value=True):
        assert main_mod._maybe_send_evening_editorial(st_sched, config.DEFAULT_SETTINGS, [], [], day_col) is True
        assert mock_col.call_count == 1
        assert main_mod._maybe_send_evening_editorial(st_sched, config.DEFAULT_SETTINGS, [], [], day_col) is False

    day_cur = datetime(2026, 12, 22, 20, 0, tzinfo=BRT)  # 22 % 3 == 1 -> curiosidade
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(main_mod, "generate_idol_curiosity", return_value="✨ <b>Você sabia?</b>") as mock_cur, \
         patch.object(main_mod, "send_telegram_message", return_value=True):
        assert main_mod._maybe_send_evening_editorial(st_sched, config.DEFAULT_SETTINGS, [], [], day_cur) is True
        assert mock_cur.call_count == 1

    day_spot = datetime(2026, 12, 23, 20, 0, tzinfo=BRT)  # 23 % 3 == 2 -> raio-x de faixa
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(main_mod, "generate_spotlight_track_pill", return_value="🎼 <b>Raio-X</b>") as mock_spot, \
         patch.object(main_mod, "send_telegram_message", return_value=True):
        assert main_mod._maybe_send_evening_editorial(st_sched, config.DEFAULT_SETTINGS, [], [], day_spot) is True
        assert mock_spot.call_count == 1

    # 6) Modo Raio-X de Álbum (/album -> faixa 1 -> botão album:next -> "próxima faixa" -> pergunta livre sobre instrumental)
    st_alb = {}
    calls_alb = []

    def fake_album_dd(album_name, track_number=1, focus=None):
        calls_alb.append((album_name, track_number, focus))
        return f"💿 <b>{album_name} • Faixa {track_number}</b> ({focus or 'completo'})"

    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(telegram_commands, "generate_album_track_deep_dive", side_effect=fake_album_dd), \
         patch.object(telegram_commands, "load_all_config", return_value=([], [], dict(config.DEFAULT_SETTINGS))), \
         patch.object(telegram_commands, "run_sora_agent", return_value="Na verdade é um <b>synth brass</b>!") as mock_chat:
        r1, m1 = telegram_commands._dispatch_command_with_markup("/album Miniskirt - AOA", state=st_alb)
        assert "Faixa 1" in r1 and m1 is not None
        assert st_alb["album_session"] == {"album": "Miniskirt - AOA", "track_number": 1}

        # clique em Próxima faixa -> Faixa 2
        r2, _ = telegram_commands.handle_callback_query("album:next", state=st_alb)
        assert "Faixa 2" in r2 and st_alb["album_session"]["track_number"] == 2

        # clique em Mais do instrumental -> Faixa 2 focus=instrumental
        r_inst, _ = telegram_commands.handle_callback_query("album:instrumental", state=st_alb)
        assert "instrumental" in r_inst

        # pergunta espontânea no chat recebe state com album_session automaticamente!
        r_q, m_q = telegram_commands._dispatch_command_with_markup(
            "É um saxofone no refrão?", state=st_alb, allow_free_chat=True
        )
        assert "synth brass" in r_q and m_q is not None
        assert mock_chat.call_args.kwargs["state"]["album_session"]["track_number"] == 2

        # atalho natural "próxima faixa" -> Faixa 3!
        r3, _ = telegram_commands._dispatch_command_with_markup("próxima faixa", state=st_alb, allow_free_chat=True)
        assert "Faixa 3" in r3 and st_alb["album_session"]["track_number"] == 3

    assert calls_alb == [
        ("Miniskirt - AOA", 1, None),
        ("Miniskirt - AOA", 2, None),
        ("Miniskirt - AOA", 2, "instrumental"),
        ("Miniskirt - AOA", 3, None),
    ]

    print("sora v3 (strict GG filter + mood/custom playlist + columns + album deep dive + callbacks + Friday check-in) OK")


def test_sora_agent_tool_calling_and_autonomous_actions():
    # 1) Loop agêntico: Gemini chama search_music_catalog + remember_taste e depois sintetiza resposta
    st = {}
    tool_events = []
    gemini_turns = [
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {"functionCall": {"name": "search_music_catalog", "args": {"query": "Spica", "entity": "album"}}},
                            {"functionCall": {"name": "remember_taste", "args": {"note": "curte nugus vocais da 2ª geração"}}},
                        ],
                    }
                }
            ]
        },
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {"text": "O <b>Spica</b> é uma joia vocal da 2ª geração — vale começar por <i>Russian Roulette</i>!"}
                        ],
                    }
                }
            ]
        },
    ]

    fake_itunes_resp = MagicMock()
    fake_itunes_resp.raise_for_status.return_value = None
    fake_itunes_resp.json.return_value = {
        "results": [
            {"collectionId": 500, "artistName": "Stray Kids", "collectionName": "Filtrar", "releaseDate": "2024-01-01", "trackCount": 8},
            {"collectionId": 501, "artistName": "SPICA", "collectionName": "Russian Roulette", "releaseDate": "2012-02-08", "trackCount": 6},
        ]
    }

    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(agent, "_call_gemini_raw", side_effect=gemini_turns), \
         patch.object(security.get_http_session(), "get", return_value=fake_itunes_resp):
        reply = agent.run_sora_agent(
            "me apresenta um grupo nugu da 2ª geração com vocais absurdos",
            state=st,
            on_tool_call=lambda n, a: tool_events.append(n),
        )

    assert "Spica" in reply and "Russian Roulette" in reply
    assert tool_events == ["search_music_catalog", "remember_taste"]
    assert "curte nugus vocais da 2ª geração" in st["taste_profile"]

    # 2) search_music_catalog filtra boy groups automaticamente
    with patch.object(security.get_http_session(), "get", return_value=fake_itunes_resp):
        cat = agent._tool_search_music_catalog("Spica", "album")
    artists = [r["artist"] for r in cat["results"]]
    assert "SPICA" in artists and "Stray Kids" not in artists

    # 3) manage_group_list executa ação autônoma via group_manager
    actions_done = []
    res = agent._execute_tool(
        "manage_group_list",
        {"action": "mute", "group_name": "GrupoX"},
        state=st,
        group_manager=lambda act, grp: actions_done.append((act, grp)) or "Silenciado!",
    )
    assert res["ok"] is True and actions_done == [("mute", "GrupoX")]
    print("sora agent (Function Calling + iTunes/anti-boygroup + remember_taste + manage_group_list) OK")


def test_mega_regression_battery(tmp_path):
    # --- 1) Defesa em profundidade: boy groups e fofoca tosca vs GGs de todas as gerações ---
    must_block_artists = [
        "Stray Kids", "SKZ", "BTS", "SEVENTEEN", "NCT 127", "NCT DREAM", "ENHYPEN",
        "TXT", "TOMORROW X TOGETHER", "ATEEZ", "RIIZE", "ZEROBASEONE", "ZB1", "TWS",
        "BOYNEXTDOOR", "Jungkook", "Hyunjin", "G-Dragon", "Cha Eunwoo", "Baekhyun",
    ]
    for artist in must_block_artists:
        assert gg_filter.is_boy_group_name(artist), f"deveria bloquear boy group/solista masculino: {artist}"
        assert gg_filter.should_reject_item(artist, f"{artist} releases new single"), f"should_reject falhou para {artist}"

    must_block_gossip = [
        "December Girl Group Brand Reputation Rankings Announced",
        "Netizens criticize IVE member for airport fashion look",
        "K-netz slam idol over alleged attitude controversy",
        "Top 10 Most Beautiful K-pop Idols visuals go viral",
        "Idol sparks dating rumor after matching bracelet",
        "Netizens react to plastic surgery speculation",
    ]
    for headline in must_block_gossip:
        assert gg_filter.should_reject_item("IVE", headline), f"deveria bloquear fofoca tosca: {headline}"

    must_allow_gg = [
        ("Wonder Girls", "REBOOT 10th anniversary retrospective"),
        ("f(x)", "Pink Tape album production analysis"),
        ("AOA", "Miniskirt instrumental breakdown"),
        ("SPICA", "Russian Roulette live vocal stage"),
        ("GFRIEND", "Time for the Moon Night orchestral arrangement"),
        ("Red Velvet", "Automatic R&B production credits"),
        ("IU", "Palette album tracklist and lyrics"),
        ("Sunmi", "Full Moon and Tail concept evolution"),
        ("IVE", "IVE announces new mini album SWITCH"),
        ("Billlie", "Billlie releases cinematic concept film"),
        ("RESCENE", "RESCENE announces comeback date"),
        ("KiiiKiii", "KiiiKiii debuts with new single"),
        ("Hearts2Hearts", "Hearts2Hearts reveals debut MV"),
        ("A20 LITE", "A20 LITE debut showcase announced"),
    ]
    for grp, title in must_allow_gg:
        assert not gg_filter.is_boy_group_name(grp), f"falso positivo em boy group: {grp}"
        assert not gg_filter.should_reject_item(grp, title), f"falso positivo em should_reject: {grp} - {title}"

    # --- 2) Fallback automático de modelos (503 -> 503 -> 200) + grounding 400 retry + safetySettings ---
    ai.reset_circuit_breaker()
    called_urls = []
    seen_payloads = []

    def fake_post_fallback(url, headers=None, json=None, timeout=None):
        called_urls.append(url)
        seen_payloads.append(json)
        resp = MagicMock()
        if "gemini-flash-lite-latest" in url:
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": "Resposta via fallback lite!"}]}}]}
        else:
            resp.status_code = 503
            resp.headers = {}
            resp.raise_for_status.side_effect = requests.exceptions.HTTPError("503 Unavailable", response=resp)
        return resp

    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(security.get_http_session(), "post", side_effect=fake_post_fallback), \
         patch.object(ai.time, "sleep"):
        out_fb = ai.generate_text("teste fallback")
    assert out_fb == "Resposta via fallback lite!"
    assert any("gemini-flash-latest" in u for u in called_urls)
    assert any("gemini-2.5-flash" in u for u in called_urls)
    assert any("gemini-flash-lite-latest" in u for u in called_urls)
    assert "safetySettings" in seen_payloads[0]

    # Grounding 400 -> retenta imediatamente sem `tools` no mesmo modelo
    ai.reset_circuit_breaker()
    grounding_payloads = []

    def fake_post_grounding_400(url, headers=None, json=None, timeout=None):
        grounding_payloads.append(dict(json))
        resp = MagicMock()
        if "tools" in json:
            resp.status_code = 400
            resp.headers = {}
            resp.raise_for_status.side_effect = requests.exceptions.HTTPError("400 Tools unsupported", response=resp)
        else:
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": "Sem grounding OK"}]}}]}
        return resp

    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(security.get_http_session(), "post", side_effect=fake_post_grounding_400), \
         patch.object(ai.time, "sleep"):
        out_g = ai.generate_text("teste grounding", use_search_grounding=True)
    assert out_g == "Sem grounding OK"
    assert "tools" in grounding_payloads[0] and "tools" not in grounding_payloads[1]

    # --- 3) Agente: mode=NONE na síntese final, filtro de `thought`, e fallback garantido se MAX_TOKENS ---
    st_ag = {}
    captured_include_tools = []
    turns_max_tokens = [
        {
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [{"functionCall": {"name": "search_web_kpop", "args": {"query": "kpop girl group debut 2026"}}}],
                }
            }]
        },
        # simula Gemini 2.5 Flash gastando tokens em `thought` e devolvendo texto visível vazio!
        {
            "candidates": [{
                "finishReason": "MAX_TOKENS",
                "content": {"role": "model", "parts": [{"thought": True, "text": "pensamento interno"}]},
            }]
        },
    ]

    def fake_call_raw(contents, system_instruction, include_tools=True, max_output_tokens=2500):
        captured_include_tools.append(include_tools)
        assert "DATA DE HOJE:" in system_instruction
        return turns_max_tokens.pop(0)

    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(agent, "_call_gemini_raw", side_effect=fake_call_raw), \
         patch.object(agent, "_tool_search_web_kpop", return_value={"results": [{"title": "A20 LITE debut 2026", "snippet": "New GG"}]}), \
         patch.object(ai, "generate_text", return_value="<b>A20 LITE</b> debutou em 2026!"):
        ans_ag = agent.run_sora_agent("quais gg debutaram recentemente?", state=st_ag)
    assert ans_ag == "<b>A20 LITE</b> debutou em 2026!"
    assert "pensamento interno" not in ans_ag

    # Verifica que _tool_search_web_kpop extrai resultados DuckDuckGo e filtra boy groups
    ddg_html = (
        '<a class="result__a" href="https://x.com/1">Stray Kids World Tour 2026</a>'
        '<a class="result__snippet">Boy group tour</a>'
        '<a class="result__a" href="https://x.com/2">A20 LITE Girl Group Debut 2026</a>'
        '<a class="result__snippet">New rookie girl group debuts with synthpop single</a>'
    ).encode("utf-8")
    with patch.object(agent, "fetch_bounded_bytes", side_effect=[ddg_html, b"<rss></rss>"]):
        web_res = agent._tool_search_web_kpop("kpop girl group debut 2026")
    web_titles = [r["title"] for r in web_res["results"]]
    assert any("A20 LITE" in t for t in web_titles)
    assert not any("Stray Kids" in t for t in web_titles)

    # --- 4) Anti-repetição de músicas entre playlist e turno seguinte no chat ---
    st_rep = {}
    fake_pl_1 = {
        "title": "Vibe Provocativa",
        "intro": "Seleção:",
        "tracks": [
            {"group": "Sunmi", "song": "Full Moon", "why": "Tensão"},
            {"group": "Hwasa", "song": "Maria", "why": "Atitude"},
            {"group": "BIBI", "song": "Kazino", "why": "Mistério"},
        ],
        "outro": "Qual curtiu?",
    }
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(telegram_commands, "load_all_config", return_value=([], [], dict(config.DEFAULT_SETTINGS))), \
         patch.object(ai, "generate_json", return_value=fake_pl_1):
        r_pl, _ = telegram_commands._dispatch_command_with_markup("/playlist provocativa", state=st_rep)
    assert "Sunmi — Full Moon" in st_rep["recent_recommended_tracks"]
    assert "Hwasa — Maria" in st_rep["recent_recommended_tracks"]
    assert "BIBI — Kazino" in st_rep["recent_recommended_tracks"]

    # No turno seguinte ("mais sexy"), o histórico completo (>500 chars) e recent_recommended_tracks vão pro agente!
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(telegram_commands, "load_all_config", return_value=([], [], dict(config.DEFAULT_SETTINGS))), \
         patch.object(telegram_commands, "run_sora_agent", return_value="Novas faixas sem repetir!") as mock_ag:
        telegram_commands._dispatch_command_with_markup("mais sexy", state=st_rep, allow_free_chat=True)
    passed_st = mock_ag.call_args.kwargs["state"]
    assert "BIBI — Kazino" in passed_st["recent_recommended_tracks"]

    # --- 5) HTML entities: R&B e Q&A nunca viram R&B; / Q&A; ---
    for sample in ("R&B", "Q&A", "rock & roll", "<b>R&B</b> e <i>city pop</i>"):
        sanitized = security.sanitize_telegram_html_strict(sample)
        plain = telegram_notify.strip_html(sanitized)
        assert "R&B;" not in plain and "Q&A;" not in plain

    # --- 6) Roteamento natural de álbum/faixa e todos os 10 moods ---
    st_nat = {}
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(telegram_commands, "generate_album_track_deep_dive", return_value="💿 <b>Faixa 1</b>") as mock_alb_nat, \
         patch.object(telegram_commands, "generate_song_deep_dive", return_value="💿 <b>Raio-X</b>") as mock_trk_nat:
        r_nat_a, m_nat_a = telegram_commands._dispatch_command_with_markup(
            "raio x do album do gfriend time for the moon night", state=st_nat, allow_free_chat=True
        )
        assert "Faixa 1" in r_nat_a and m_nat_a is not None and mock_alb_nat.call_count == 1
        r_nat_t, _ = telegram_commands._dispatch_command_with_markup(
            "raio x da música Automatic do Red Velvet", state=st_nat, allow_free_chat=True
        )
        assert "Raio-X" in r_nat_t and mock_trk_nat.call_count == 1

    # Todos os 10 moods do teclado existem em MOOD_LABELS
    kb = telegram_notify.mood_selector_keyboard()
    cb_keys = [btn["callback_data"] for row in kb["inline_keyboard"] for btn in row]
    assert len(cb_keys) == 11  # 10 moods + custom
    for k in cb_keys:
        if k != "mood:custom":
            assert k.split(":", 1)[1] in ai.MOOD_LABELS

    print("mega regression battery (GG/boygroup + 503/400 fallback + agent thinking/DDG + anti-repeat + R&B + natural routing + 10 moods) OK")


def test_selcas_calendar_shelf_feedback_and_photo_upload():
    from datetime import date

    today = date(2026, 12, 22)
    # 1) Diferenciação precisa de selca NOVA vs throwback/fanart/meme pela data YYMMDD
    assert sns_selcas.parse_yymmdd_date("261222 Wonyoung Instagram Update") == date(2026, 12, 22)
    assert sns_selcas.is_fresh_selca_post("261222 Wonyoung Instagram Update", today_date=today)
    assert sns_selcas.is_fresh_selca_post("261221 Karina Bubble Update (translation)", today_date=today)
    assert not sns_selcas.is_fresh_selca_post("190510 Eunha Instagram Update", today_date=today)  # foto antiga!
    assert not sns_selcas.is_fresh_selca_post("261222 Wonyoung Throwback", today_date=today)
    assert not sns_selcas.is_fresh_selca_post("261222 IVE Fanart", today_date=today)
    assert not sns_selcas.is_fresh_selca_post("261222 Funny Meme", today_date=today)

    # 2) fetch_fresh_selcas extrai imagem direta i.redd.it + filtra throwbacks
    now_struct = time.gmtime()
    selca_rss = f"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <title>261222 Wonyoung Instagram Update</title>
        <link href="https://www.reddit.com/r/IVE/comments/abc1"/>
        <updated>{time.strftime('%Y-%m-%dT%H:%M:%SZ', now_struct)}</updated>
        <content type="html">&lt;a href="https://i.redd.it/wonyoung_new.jpg"&gt;[link]&lt;/a&gt; Selca fofa</content>
      </entry>
      <entry>
        <title>201105 Old Instagram Throwback</title>
        <link href="https://www.reddit.com/r/IVE/comments/abc2"/>
        <updated>{time.strftime('%Y-%m-%dT%H:%M:%SZ', now_struct)}</updated>
        <content type="html">&lt;a href="https://i.redd.it/old.jpg"&gt;[link]&lt;/a&gt;</content>
      </entry>
    </feed>""".encode("utf-8")

    st_sc = {}
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("GEMINI_API_KEY", None)
        with patch.object(sns_selcas, "fetch_bounded_bytes", return_value=selca_rss):
            found = sns_selcas.fetch_fresh_selcas(
                state=st_sc,
                favorite_groups=[{"name": "IVE", "subreddit": "IVE"}],
                today_date=today,
            )
    assert len(found) == 1
    assert found[0]["image_url"] == "https://i.redd.it/wonyoung_new.jpg"
    assert "Wonyoung" in found[0]["caption"]

    # 3) send_telegram_photo faz upload direto dos bytes (multipart) quando URL externa falha!
    upload_calls = []

    def fake_tg_post(url, json=None, data=None, files=None, timeout=None):
        upload_calls.append((bool(json), bool(files)))
        r = MagicMock()
        if json is not None:
            r.status_code = 400
            r.text = "Bad Request: failed to get HTTP URL content"
        else:
            r.status_code = 200
            r.text = '{"ok": true}'
        return r

    with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}), \
         patch.object(security.get_http_session(), "post", side_effect=fake_tg_post), \
         patch.object(telegram_notify, "fetch_bounded_bytes", return_value=b"\xff\xd8\xffFAKEJPG"), \
         patch.object(telegram_notify.time, "sleep"):
        ok_up = telegram_notify.send_telegram_photo("https://i.redd.it/wonyoung_new.jpg", "📸 <b>IVE</b>")
    assert ok_up is True and upload_calls == [(True, False), (False, True)]

    # 4) Agenda de comebacks + lembrete na véspera (filtra boy group e não repete!)
    st_cal = {}
    dt_now = datetime(2026, 12, 22, 20, 0, tzinfo=BRT)
    fake_extracted = [
        {"group": "Stray Kids", "date": "2026-12-23", "title": "Boy Album", "kind": "comeback"},
        {"group": "IVE", "date": "2026-12-23", "title": "SWITCH", "kind": "comeback"},
        {"group": "OldGG", "date": "2026-11-01", "title": "Passado", "kind": "comeback"},
    ]
    dummy_items = [UpdateItem(id="c1", group="IVE", source="kpop_rss", kind="comeback", title="IVE SWITCH Dec 23")]
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(comeback_calendar, "generate_json", return_value=fake_extracted):
        added = comeback_calendar.extract_and_update_calendar(dummy_items, st_cal, now_local=dt_now)
    assert added == 1
    assert len(st_cal["comeback_calendar"]) == 1 and st_cal["comeback_calendar"][0]["group"] == "IVE"

    rem1 = comeback_calendar.get_eve_reminders(st_cal, now_local=dt_now)
    assert rem1 is not None and "IVE" in rem1 and "SWITCH" in rem1
    assert comeback_calendar.get_eve_reminders(st_cal, now_local=dt_now) is None  # não repete!

    cal_view = comeback_calendar.format_calendar_view(st_cal, now_local=dt_now, live_fallback=False)
    assert "23/12" in cal_view and "IVE" in cal_view

    # 5) Estante de álbuns (/estante + shelf:resume:0) + Feedback (❤️ / 👎) + Capa de álbum
    st_sh = {"chat_history": [{"role": "model", "text": "🎧 Noite Synthwave GG\nfaixas..."}]}
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(telegram_commands, "generate_album_track_deep_dive", return_value="💿 <b>Faixa ok</b>") as mock_alb:
        telegram_commands._dispatch_command_with_markup("/album REBOOT - Wonder Girls", state=st_sh)
        r_sh, m_sh = telegram_commands._dispatch_command_with_markup("/estante", state=st_sh)
        assert "REBOOT - Wonder Girls" in r_sh and m_sh is not None
        # clicar em shelf:resume:0 avança pra Faixa 2!
        telegram_commands.handle_callback_query("shelf:resume:0", state=st_sh)
        assert mock_alb.call_args_list[-1].kwargs["track_number"] == 2

        r_like, _ = telegram_commands.handle_callback_query("feedback:like", state=st_sh)
        assert "Anotado" in r_like and any("curtiu:" in t for t in st_sh["taste_profile"])
        r_dis, _ = telegram_commands.handle_callback_query("feedback:dislike", state=st_sh)
        assert "calibrar" in r_dis and len(st_sh["disliked_vibes"]) == 1

    # 6) Prompt customizado desacoplado (env > arquivo local > default público)
    with tempfile.TemporaryDirectory() as tmp_p:
        local_p = os.path.join(tmp_p, "persona_local.txt")
        with patch.object(ai, "_LOCAL_PERSONA_PATH", local_p):
            with patch.dict(os.environ, {"SORA_CUSTOM_PROMPT": ""}):
                assert ai.get_system_prompt() == ai.DEFAULT_SORA_SYSTEM_PROMPT
            with open(local_p, "w", encoding="utf-8") as f:
                f.write("Persona local secreta")
            with patch.dict(os.environ, {"SORA_CUSTOM_PROMPT": ""}):
                assert ai.get_system_prompt() == "Persona local secreta"
            with patch.dict(os.environ, {"SORA_CUSTOM_PROMPT": "Persona do GitHub Secret"}):
                assert ai.get_system_prompt() == "Persona do GitHub Secret"

    print("selcas (YYMMDD + i.redd.it + bytes upload) + comeback calendar + album shelf + feedback + custom prompt OK")


def test_webhook_server_gist_sync_and_503_failfast():
    """Valida servidor HTTP rápido (`webhook_server.py`), fail-fast em 503 do
    Gemini e sincronização opcional de estado via GitHub Gist."""
    import http.client
    import threading
    import state as state_mod
    import webhook_server

    # 1) verify_webhook_secret (fail-closed quando configurado)
    assert webhook_server.verify_webhook_secret("abc", expected_secret="abc") is True
    assert webhook_server.verify_webhook_secret("wrong", expected_secret="abc") is False
    assert webhook_server.verify_webhook_secret("", expected_secret="abc") is False
    assert webhook_server.verify_webhook_secret("", expected_secret="") is True

    # 2) handle_telegram_update: mensagem + typing + callback_query + ignora outro chat
    sent_msgs = []
    actions = []
    cb_acks = []
    saved_states = []

    with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "12345"}), \
         patch.object(webhook_server, "load_state", return_value={}), \
         patch.object(webhook_server, "save_state", side_effect=lambda s: saved_states.append(dict(s))), \
         patch.object(webhook_server, "send_chat_action", side_effect=lambda a="typing": actions.append(a)), \
         patch.object(webhook_server, "answer_callback_query", side_effect=lambda cid, text=None: cb_acks.append((cid, text))), \
         patch.object(webhook_server, "_send_reply", side_effect=lambda r, m: sent_msgs.append((r, m))), \
         patch.object(webhook_server, "_dispatch_command_with_markup", return_value=("Oi!", None)), \
         patch.object(webhook_server, "handle_callback_query", return_value=("Playlist!", None)):
        # outro chat -> ignorado
        assert webhook_server.handle_telegram_update({"message": {"chat": {"id": 999}, "text": "oi"}}) is False
        assert not sent_msgs

        # chat correto -> typing + reply
        assert webhook_server.handle_telegram_update({"update_id": 7001, "message": {"chat": {"id": 12345}, "text": "/help"}}) is True
        assert actions[-1] == "typing" and sent_msgs[-1][0] == "Oi!"

        # retry do Telegram com o mesmo update_id -> ignorado sem duplicar resposta!
        prev_len = len(sent_msgs)
        assert webhook_server.handle_telegram_update({"update_id": 7001, "message": {"chat": {"id": 12345}, "text": "/help"}}) is False
        assert len(sent_msgs) == prev_len

        # callback_query -> answerCallbackQuery + typing + reply
        assert webhook_server.handle_telegram_update({
            "callback_query": {"id": "cb1", "data": "mood:energia", "message": {"chat": {"id": 12345}}}
        }) is True
        assert cb_acks and cb_acks[0][0] == "cb1" and cb_acks[0][1] and len(actions) == 2 and sent_msgs[-1][0] == "Playlist!"

    # 3) HTTP server real em porta efêmera (GET /health, POST /webhook 401 vs 200)
    srv = webhook_server.ThreadingHTTPServer(("127.0.0.1", 0), webhook_server.SoraWebhookHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with patch.dict(os.environ, {"TELEGRAM_WEBHOOK_SECRET": "segredo-top", "TELEGRAM_CHAT_ID": "12345"}), \
             patch.object(webhook_server, "handle_telegram_update", return_value=True) as mock_h:
            # GET /health -> 200
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            assert resp.status == 200
            assert json.loads(resp.read().decode())["status"] == "ok"
            conn.close()

            # POST /webhook sem secret -> 401
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request(
                "POST",
                "/webhook",
                body=b'{"message":{"chat":{"id":12345},"text":"oi"}}',
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 401
            conn.close()

            # POST /webhook com secret válido -> 200
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request(
                "POST",
                "/webhook",
                body=b'{"message":{"chat":{"id":12345},"text":"oi"}}',
                headers={
                    "Content-Type": "application/json",
                    "X-Telegram-Bot-Api-Secret-Token": "segredo-top",
                },
            )
            resp = conn.getresponse()
            assert resp.status == 200
            assert json.loads(resp.read().decode())["ok"] is True
            assert mock_h.call_count == 1
            conn.close()
    finally:
        srv.shutdown()
        srv.server_close()

    # 4) Fail-fast em 503 no Gemini: pula imediatamente pro próximo modelo (sem 2x retry no 1º modelo!)
    ai.reset_circuit_breaker()
    called_urls = []

    def fake_503_then_ok(url, **kwargs):
        called_urls.append(url)
        r = MagicMock()
        if len(called_urls) == 1:
            r.status_code = 503
            r.raise_for_status.side_effect = requests.exceptions.HTTPError(response=r)
            return r
        r.status_code = 200
        r.raise_for_status.return_value = None
        r.json.return_value = {"candidates": [{"content": {"parts": [{"text": "Resposta rápida!"}]}}]}
        return r

    fake_sess = MagicMock()
    fake_sess.post.side_effect = fake_503_then_ok
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(ai, "get_http_session", return_value=fake_sess):
        out = ai.generate_text("oi")
        assert out == "Resposta rápida!"
        assert len(called_urls) == 2
        assert called_urls[0] != called_urls[1]  # trocou de modelo imediatamente no 1º 503!

    # 5) Gist sync opcional no state.py
    gist_sess = MagicMock()
    get_resp = MagicMock(status_code=200)
    get_resp.json.return_value = {"files": {"seen.json": {"content": '{"from_gist": true}'}}}
    patch_resp = MagicMock(status_code=200)
    gist_sess.get.return_value = get_resp
    gist_sess.patch.return_value = patch_resp
    with patch.dict(os.environ, {"STATE_GIST_ID": "abc123", "STATE_GIST_TOKEN": "ghp_fake"}), \
         patch.object(state_mod, "get_http_session", return_value=gist_sess):
        loaded = state_mod._load_from_gist("abc123", "ghp_fake")
        assert loaded == {"from_gist": True}
        assert state_mod._save_to_gist({"ok": 1}, "abc123", "ghp_fake") is True
        assert gist_sess.patch.call_count == 1

    # 6) Janela real do Almoço (12h–14h59, nunca 16h!) + Noite (20h+)
    brt = timezone(timedelta(hours=-3))
    cfg_hours = {"timezone": "America/Sao_Paulo", "edition_hours": [12, 20]}
    assert main_mod._determine_edition_slot(cfg_hours, {}, now_dt=datetime(2026, 12, 24, 12, 5, tzinfo=brt))[1] == "almoco"
    assert main_mod._determine_edition_slot(cfg_hours, {}, now_dt=datetime(2026, 12, 24, 16, 0, tzinfo=brt)) is None
    assert main_mod._determine_edition_slot(cfg_hours, {}, now_dt=datetime(2026, 12, 24, 20, 5, tzinfo=brt))[1] == "noite"

    # 7) /buzz usa manchetes reais ao vivo (sem google_search grounding instável)
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(ai, "_fetch_live_gg_buzz_headlines", return_value=["- IVE announces comeback (Thu, 24 Dec 2026)"]), \
         patch.object(ai, "generate_text", return_value="🔥 <b>Em alta na bolha GG</b>\n\n• <b>IVE</b> agitou a cena!") as mock_gt:
        buzz_out = ai.generate_gg_twitter_buzz(favorite_groups=["IVE"])
        assert buzz_out and "IVE" in buzz_out
        assert mock_gt.call_args.kwargs.get("use_search_grounding") in (None, False)

    # 8) /status + album:choreo + Gist text sync (groups_bot.yaml)
    st_diag = {
        "chat_history": [{"role": "user", "text": "oi"}],
        "taste_profile": ["curtiu: synthpop"],
        "album_shelf": [{"album": "IVE EMPATHY", "last_track": 2}],
        "album_session": {"album": "IVE EMPATHY", "track_number": 2},
        "comeback_calendar": [{"group": "IVE", "date": "2027-01-15"}],
    }
    status_txt, _ = telegram_commands._dispatch_command_with_markup("/status", state=st_diag)
    assert "Status da Sora" in status_txt and "1 turnos recentes" in status_txt and "IVE" in status_txt

    kb = telegram_notify.album_session_keyboard()
    assert any(btn.get("callback_data") == "album:choreo" for row in kb["inline_keyboard"] for btn in row)
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(telegram_commands, "generate_album_track_deep_dive", return_value="💃 <b>Coreografia ok</b>") as mock_ch:
        r_ch, _ = telegram_commands.handle_callback_query("album:choreo", state=st_diag)
        assert "Coreografia ok" in r_ch and mock_ch.call_args.kwargs["focus"] == "choreo"

    gist_txt_sess = MagicMock()
    gist_txt_sess.patch.return_value = MagicMock(status_code=200)
    with patch.dict(os.environ, {"STATE_GIST_ID": "abc123", "STATE_GIST_TOKEN": "ghp_fake"}), \
         patch.object(state_mod, "get_http_session", return_value=gist_txt_sess):
        assert state_mod.save_gist_text("groups_bot.yaml", "groups: []\n") is True

    print("webhook server + 503 fail-fast + Gist sync (seen + groups) + edition window + buzz + /status + choreo OK")


def test_adversarial_production_regressions():
    """Bateria adversarial focada nos bugs reais encontrados em produção:
    1. `/mood <descrição>` nunca pode ficar mudo (deve montar playlist direto);
    2. Comandos `/desconhecidos` nunca podem ficar mudos no chat livre;
    3. Kaomojis com `<` (ex: `(^_<)〜☆`, `(>_<)`, `<3`) e `R&B` nunca podem truncar/corromper no HTML sanitizer;
    4. Bluesky `/selcas` extrai fotos `fullsize`, rejeita throwbacks YYMMDD e boy groups;
    5. YouTube Stages RSS extrai stages de GGs (IVE, TWICE), rejeita BTS/Stray Kids e teasers, e `/stages` responde links."""
    from datetime import date as _date
    import json as _json
    from sources import sns_selcas, youtube_stages

    # 1) /mood com texto descritivo vai direto pra _playlist_command!
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
         patch.object(telegram_commands, "generate_mood_playlist", return_value=("🎧 <b>Cherish vibes</b>", ["ILLIT — Cherish"])) as mock_pl:
        r_mood, m_mood = telegram_commands._dispatch_command_with_markup(
            "/mood no sentido de cherish, kiss and tell e etc",
            state={},
            allow_free_chat=True,
        )
        assert r_mood and "Cherish vibes" in r_mood
        assert "cherish, kiss and tell" in mock_pl.call_args.args[0].lower()

    # 2) Comando /inexistente nunca mais fica mudo no chat livre
    r_unk, m_unk = telegram_commands._dispatch_command_with_markup(
        "/comandoxpto",
        state={},
        allow_free_chat=True,
    )
    assert r_unk and "/help" in r_unk and m_unk is not None

    # 3) Kaomojis com `<`, `<3`, `R&B`, negrito e defesa XSS no sanitizer HTML
    raw_msg = "Olá! Curti muito esse R&B (^_<)〜☆ (>_<) <3 <b>IVE</b> <script>alert(1)</script>"
    clean_html = security.sanitize_telegram_html_strict(raw_msg, allowed_urls=set())
    assert "(^_&lt;)〜☆" in clean_html
    assert "(&gt;_&lt;)" in clean_html or "(>_&lt;)" in clean_html
    assert "&lt;3" in clean_html
    assert "R&amp;B" in clean_html and "R&B;" not in clean_html
    assert "<b>IVE</b>" in clean_html
    assert "<script>" not in clean_html

    # 4) Bluesky /selcas (searchActors + getAuthorFeed): foto direta + barra throwback YYMMDD + barra boy group
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    fake_actors = _json.dumps({
        "actors": [{"handle": "iveupdates.bsky.social", "displayName": "IVE Updates"}]
    }).encode("utf-8")
    fake_bsky_feed = _json.dumps({
        "feed": [
            {"post": {
                "uri": "at://did:plc:1/app.bsky.feed.post/ok1",
                "record": {"text": "270102 IVE Wonyoung Bubble update!", "createdAt": now_iso},
                "embed": {"images": [{"fullsize": "https://cdn.bsky.app/img/feed_fullsize/plain/did:plc:1/ok1@jpeg"}]},
            }},
            {"post": {
                "uri": "at://did:plc:1/app.bsky.feed.post/old1",
                "record": {"text": "220501 IVE throwback selca", "createdAt": now_iso},
                "embed": {"images": [{"fullsize": "https://cdn.bsky.app/img/feed_fullsize/plain/did:plc:1/old1@jpeg"}]},
            }},
            {"post": {
                "uri": "at://did:plc:1/app.bsky.feed.post/bg1",
                "record": {"text": "270102 Stray Kids Hyunjin selca", "createdAt": now_iso},
                "embed": {"images": [{"fullsize": "https://cdn.bsky.app/img/feed_fullsize/plain/did:plc:1/bg1@jpeg"}]},
            }},
        ]
    }).encode("utf-8")
    with patch.object(
        sns_selcas,
        "fetch_bounded_bytes",
        side_effect=lambda u, **kw: fake_actors if "searchActors" in u else fake_bsky_feed,
    ):
        bsky_items = sns_selcas._fetch_bluesky_selcas("IVE", today_date=_date(2027, 1, 2))
        assert len(bsky_items) == 1
        assert "cdn.bsky.app" in bsky_items[0]["image_url"]
        assert bsky_items[0]["kind"] == "bubble"

    # 4b) Canal público do Telegram (`t.me/s/{canal}`) extrai fotos diretas e barra boy groups/throwbacks
    fake_tg_html = f"""
    <div class="tgme_widget_message_wrap">
      <div class="tgme_widget_message" data-post="iveupdates/999">
        <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.cdn-telegram.org/file/ive_ok.jpg')"></a>
        <div class="tgme_widget_message_text">270102 IVE Wonyoung fansite preview</div>
        <time datetime="{now_iso}"></time>
      </div>
    </div>
    <div class="tgme_widget_message_wrap">
      <div class="tgme_widget_message" data-post="iveupdates/998">
        <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.cdn-telegram.org/file/old.jpg')"></a>
        <div class="tgme_widget_message_text">220501 IVE throwback</div>
        <time datetime="{now_iso}"></time>
      </div>
    </div>
    """.encode("utf-8")
    with patch.object(sns_selcas, "fetch_bounded_bytes", return_value=fake_tg_html):
        tg_items = sns_selcas._fetch_telegram_channel_selcas("IVE", today_date=_date(2027, 1, 2))
        assert len(tg_items) == 1
        assert tg_items[0]["image_url"] == "https://cdn4.cdn-telegram.org/file/ive_ok.jpg"
        assert tg_items[0]["subreddit"] == "t.me/iveupdates"

    # 5) YouTube Stages RSS: aceita stage de IVE, rejeita BTS e Teaser, e /stages formata links
    pub_rfc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fake_yt_rss = f"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <yt:videoId>vid_ive_1</yt:videoId>
        <title>[2026 MBC Gayo] IVE - REBEL HEART (Live Stage)</title>
        <link rel="alternate" href="https://www.youtube.com/watch?v=vid_ive_1"/>
        <published>{pub_rfc}</published>
      </entry>
      <entry>
        <yt:videoId>vid_bts_1</yt:videoId>
        <title>[2026 MBC Gayo] BTS - Dynamite (Live Stage)</title>
        <link rel="alternate" href="https://www.youtube.com/watch?v=vid_bts_1"/>
        <published>{pub_rfc}</published>
      </entry>
      <entry>
        <yt:videoId>vid_teaser_1</yt:videoId>
        <title>IVE - Official Teaser</title>
        <link rel="alternate" href="https://www.youtube.com/watch?v=vid_teaser_1"/>
        <published>{pub_rfc}</published>
      </entry>
    </feed>""".encode("utf-8")

    with patch.object(youtube_stages, "fetch_bounded_bytes", return_value=fake_yt_rss):
        st_items = youtube_stages._fetch_channel_stages(
            {"name": "MBCkpop", "channel_id": "UCe52oeb7Xv_KaJsEzcKXJJg"},
            favorite_names=[],
            muted_set=set(),
            max_age_days=7,
        )
        assert len(st_items) == 1
        assert st_items[0].group == "IVE" and "vid_ive_1" in st_items[0].url

    with patch.object(telegram_commands, "fetch_recent_gg_stages", return_value=st_items):
        r_st, m_st = telegram_commands._dispatch_command_with_markup("/stages IVE", state={})
        assert "IVE" in r_st and "vid_ive_1" in r_st and "MBCkpop" in r_st

    print("adversarial production regressions (/mood args, unknown /cmd, kaomoji HTML, Bluesky selcas, YT stages) OK")


def test_all_sora_skills_matrix(tmp_path):
    """Matriz completa testando TODAS as skills, comandos, aliases (@botname),
    callbacks inline, memória/pending_input, rate limit e batching longo da Sora."""
    import config as config_mod
    orig_bot = telegram_commands.GROUPS_BOT_PATH
    orig_cur = telegram_commands.CURATED_GROUPS_PATH
    bot_yaml = os.path.join(tmp_path, "skills_groups_bot.yaml")
    cur_yaml = os.path.join(tmp_path, "skills_groups.yaml")
    with open(cur_yaml, "w", encoding="utf-8") as f:
        f.write("settings:\n  radar_enabled: true\ngroups: []\nmuted_groups: []\n")

    telegram_commands.GROUPS_BOT_PATH = bot_yaml
    telegram_commands.CURATED_GROUPS_PATH = cur_yaml
    try:
        st = {
            "comeback_calendar": [{"group": "IVE", "date": "2027-02-10", "title": "New Mini"}],
            "chat_history": [{"role": "model", "text": "🎧 Synthwave Noturno"}],
        }

        # 1) Todos os aliases de ajuda (incluindo @sora_bot)
        for cmd in ("/help", "/start", "/commands", "/comandos", "/ajuda", "/menu", "/help@sora_bot"):
            r, m = telegram_commands._dispatch_command_with_markup(cmd, state=st, allow_free_chat=True)
            assert r and "Sora" in r and m is not None, f"Falhou em {cmd}"

        # 2) /status e aliases
        for cmd in ("/status", "/saude", "/diagnostico"):
            r, _ = telegram_commands._dispatch_command_with_markup(cmd, state=st, allow_free_chat=True)
            assert r and "Status da Sora" in r, f"Falhou em {cmd}"

        # 3) /mood sem args (botões) e /mood com args (playlist direta)
        r_m0, m_m0 = telegram_commands._dispatch_command_with_markup("/mood", state=st, allow_free_chat=True)
        assert r_m0 and m_m0 and len(m_m0["inline_keyboard"]) >= 5
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
             patch.object(telegram_commands, "generate_mood_playlist", return_value=("🎧 <b>Vibe</b>", ["ILLIT — Cherish"])):
            r_m1, m_m1 = telegram_commands._dispatch_command_with_markup("/mood vibe dream pop", state=st, allow_free_chat=True)
            assert r_m1 and "Vibe" in r_m1 and "ILLIT — Cherish" in st.get("recent_recommended_tracks", [])

            # 4) /playlist sem args -> pending_input -> próxima mensagem vira playlist!
            r_p0, _ = telegram_commands._dispatch_command_with_markup("/playlist", state=st, allow_free_chat=True)
            assert st.get("pending_input") == "playlist_description"
            r_p1, _ = telegram_commands._dispatch_command_with_markup("synthpop 80s noturno", state=st, allow_free_chat=True)
            assert r_p1 and "Vibe" in r_p1 and "pending_input" not in st

        # 5) /album sem args -> pending_input -> "quero IVE EMPATHY" -> limpa prefixo -> Faixa 1 -> "próxima faixa" -> Faixa 2
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
             patch.object(telegram_commands, "generate_album_track_deep_dive", return_value="💿 <b>Raio-X</b>") as mock_alb:
            telegram_commands._dispatch_command_with_markup("/album", state=st, allow_free_chat=True)
            assert st.get("pending_input") == "album_name"
            r_a1, m_a1 = telegram_commands._dispatch_command_with_markup("quero IVE EMPATHY", state=st, allow_free_chat=True)
            assert r_a1 and mock_alb.call_args.args[0] == "IVE EMPATHY" and mock_alb.call_args.kwargs["track_number"] == 1
            # atalho natural "próxima faixa"
            r_a2, _ = telegram_commands._dispatch_command_with_markup("próxima faixa", state=st, allow_free_chat=True)
            assert r_a2 and mock_alb.call_args.kwargs["track_number"] == 2

            # 6) /estante + shelf:resume:0 + shelf:resume:99 (out-of-bounds não quebra!)
            r_sh, m_sh = telegram_commands._dispatch_command_with_markup("/estante", state=st, allow_free_chat=True)
            assert "IVE EMPATHY" in r_sh and m_sh is not None
            telegram_commands.handle_callback_query("shelf:resume:0", state=st)
            assert mock_alb.call_args.kwargs["track_number"] == 3
            r_oob, _ = telegram_commands.handle_callback_query("shelf:resume:99", state=st)
            assert r_oob and "Estante" in r_oob

            # 7) Todos os botões album:* (next, instrumental, lyrics, choreo, change)
            for cb_act, expected_focus in [("instrumental", "instrumental"), ("lyrics", "lyrics"), ("choreo", "choreo")]:
                r_cb, _ = telegram_commands.handle_callback_query(f"album:{cb_act}", state=st)
                assert r_cb and mock_alb.call_args.kwargs["focus"] == expected_focus
            r_chg, _ = telegram_commands.handle_callback_query("album:change", state=st)
            assert r_chg and st.get("pending_input") == "album_name"
            st.pop("pending_input", None)

        # 8) /faixa + roteamento natural de faixa/álbum
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
             patch.object(telegram_commands, "generate_song_deep_dive", return_value="💿 <b>Miniskirt</b>") as mock_sg:
            r_f1, _ = telegram_commands._dispatch_command_with_markup("/faixa Miniskirt - AOA", state=st, allow_free_chat=True)
            assert "Miniskirt" in r_f1
            r_f2, _ = telegram_commands._dispatch_command_with_markup("raio x da música Psycho do Red Velvet", state=st, allow_free_chat=True)
            assert mock_sg.call_count == 2

        # 9) /coluna, /curiosidade, /buzz, /descobrir, /calendario, /edicao
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
             patch.object(telegram_commands, "generate_kpop_column", return_value="🎙️ <b>Coluna</b>"), \
             patch.object(telegram_commands, "generate_idol_curiosity", return_value="✨ <b>Curiosidade</b>"), \
             patch.object(telegram_commands, "generate_gg_twitter_buzz", return_value="🔥 <b>Em alta</b>"), \
             patch.object(telegram_commands, "generate_group_discovery", return_value="💎 <b>Descoberta</b>"):
            for cmd, expected in [
                ("/coluna synthpop", "Coluna"),
                ("/curiosidade Red Velvet", "Curiosidade"),
                ("/buzz", "Em alta"),
                ("/trending", "Em alta"),
                ("/descobrir", "Descoberta"),
                ("/calendario", "Agenda de Comebacks"),
                ("/edicao", "novidades acumuladas"),
            ]:
                # zera rate limit pra testar todos os comandos em sequência
                st["chat_rate_limit"] = []
                r_c, _ = telegram_commands._dispatch_command_with_markup(cmd, state=st, allow_free_chat=True)
                assert r_c and expected.lower() in r_c.lower(), f"Falhou em {cmd}: {r_c}"

        # 10) /selcas (vazio e com item) e /stages (vazio e com item)
        with patch.object(telegram_commands, "fetch_fresh_selcas", return_value=[]):
            r_s0, _ = telegram_commands._dispatch_command_with_markup("/selcas IVE", state=st)
            assert "Não encontrei selcas" in r_s0
        with patch.object(telegram_commands, "fetch_recent_gg_stages", return_value=[]):
            r_st0, _ = telegram_commands._dispatch_command_with_markup("/stages IVE", state=st)
            assert "Não encontrei performances" in r_st0

        # 11) Gestão de grupos: /fav, /listgroups, /pausegroup, /resumegroup, /unfav, /mute, /muted, /unmute
        with patch.object(telegram_commands, "find_channel_id", return_value="UC123"), \
             patch.object(telegram_commands, "find_artist_id", return_value="456"), \
             patch.object(telegram_commands, "load_all_config", side_effect=lambda: config_mod.load_all_config(cur_yaml, bot_yaml)), \
             patch.object(telegram_commands, "load_config", side_effect=lambda: config_mod.load_config(cur_yaml, bot_yaml)), \
             patch.object(telegram_commands, "load_muted_groups", side_effect=lambda: config_mod.load_muted_groups(cur_yaml, bot_yaml)):
            assert "adicionado" in telegram_commands._dispatch_command("/fav IVE", state=st).lower()
            assert "IVE" in telegram_commands._dispatch_command("/listgroups", state=st)
            assert "pausado" in telegram_commands._dispatch_command("/pausegroup IVE", state=st).lower()
            assert "reativado" in telegram_commands._dispatch_command("/resumegroup IVE", state=st).lower()
            assert "removido" in telegram_commands._dispatch_command("/unfav IVE", state=st).lower()
            assert "newjeans" in telegram_commands._dispatch_command("/mute NewJeans", state=st).lower()
            assert "NewJeans" in telegram_commands._dispatch_command("/muted", state=st)
            assert "newjeans" in telegram_commands._dispatch_command("/unmute NewJeans", state=st).lower()

        # 12) Todos os callbacks action:*, feedback:*, mood:* e callback inválido
        st["chat_rate_limit"] = []
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}), \
             patch.object(telegram_commands, "generate_mood_playlist", return_value=("🎧 <b>Ok</b>", [])), \
             patch.object(telegram_commands, "generate_kpop_column", return_value="🎙️ <b>Ok</b>"), \
             patch.object(telegram_commands, "generate_idol_curiosity", return_value="✨ <b>Ok</b>"), \
             patch.object(telegram_commands, "generate_gg_twitter_buzz", return_value="🔥 <b>Ok</b>"), \
             patch.object(telegram_commands, "generate_group_discovery", return_value="💎 <b>Ok</b>"), \
             patch.object(telegram_commands, "fetch_fresh_selcas", return_value=[]):
            for cb in (
                "mood:energia", "mood:melancolica", "mood:bsides", "mood:custom",
                "feedback:like", "feedback:dislike",
                "action:album", "action:selcas", "action:mood",
                "action:coluna", "action:curiosidade", "action:buzz", "action:descobrir",
            ):
                st["chat_rate_limit"] = []
                r_cb, _ = telegram_commands.handle_callback_query(cb, state=st)
                assert r_cb is not None, f"Callback {cb} retornou None!"
            assert telegram_commands.handle_callback_query("unknown:xyz", state=st) == (None, None)
            assert telegram_commands.handle_callback_query("", state=st) == (None, None)

        # 13) Batching de mensagem gigante sem quebra de linha (>4096 chars não perde texto!)
        giant = "A" * 5000
        batches = telegram_notify.build_message_batches([giant])
        assert "".join(batches) == giant and all(len(b) <= telegram_notify.TELEGRAM_MESSAGE_LIMIT for b in batches)
    finally:
        telegram_commands.GROUPS_BOT_PATH = orig_bot
        telegram_commands.CURATED_GROUPS_PATH = orig_cur

    print("all sora skills matrix (20+ commands, 18 callbacks, natural routing, pending flows, long-line batching) OK")


def run_all():
    with tempfile.TemporaryDirectory() as tmp_path, patch.object(main_mod, "check_youtube_stages", return_value=[]):
        test_state_roundtrip(tmp_path)
        test_config_settings_and_muted_groups(tmp_path)
        test_telegram_html_escaping_and_400_fallback()
        test_telegram_instant_alert_formatting()
        test_telegram_edition_fallback_groups_favorites_radar_and_shorts()
        test_build_message_batches()
        test_ai_retry_on_429_and_no_retry_on_400()
        test_ai_compose_daily_edition_validates_urls_cleanly()
        test_kpop_radar_filters_boygroups_muted_and_promotes_favorites()
        test_youtube_classifies_videos_and_filters_agency_channel()
        test_itunes_artwork_links_and_old_discography_protection()
        test_google_news_batched_curation_and_seen_window()
        test_melon_cache_empty_guard_cooldown_and_milestones()
        test_main_daily_edition_slots_and_instant_alerts(tmp_path)
        test_main_source_health_alerts_after_3_failures(tmp_path)
        test_telegram_commands_mute_fav_edicao_and_free_chat(tmp_path)
        test_process_webhook_update_free_chat_and_ignores_other_chat(tmp_path)
        test_weekly_digest_editorial_and_fallback(tmp_path)
        test_security_redaction_url_validation_html_sanitizer_and_limits()
        test_performance_etag_circuit_breaker_chunking_and_webhook_skip(tmp_path)
        test_end_to_end_ampersand_urls_legacy_state_and_late_mute(tmp_path)
        test_sora_v3_strict_gg_filter_mood_playlist_columns_and_callbacks(tmp_path)
        test_sora_agent_tool_calling_and_autonomous_actions()
        test_mega_regression_battery(tmp_path)
        test_selcas_calendar_shelf_feedback_and_photo_upload()
        test_webhook_server_gist_sync_and_503_failfast()
        test_adversarial_production_regressions()
        test_all_sora_skills_matrix(tmp_path)
    print("\nTODOS OS TESTES PASSARAM")


if __name__ == "__main__":
    run_all()
