"""Bateria de testes AO VIVO (rede real) para detectar falhas reais de produção:
- Canais RSS de stages/performances do YouTube (verifica se cada channel_id está 200 OK);
- API pública do Bluesky para /selcas (IVE, TWICE, aespa) com fotos reais;
- Feeds RSS do Radar (Soompi, Allkpop, Kpopmap, NME, Reddit);
- API do iTunes (tracklist real de IVE EMPATHY);
- API da Wikipedia (contexto real de IVE EMPATHY);
- Buzz ao vivo de girl groups (zero boy groups).

Uso:
    .venv\\Scripts\\python.exe tests\\test_live_smoke.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import ai  # noqa: E402
from gg_filter import mentions_boy_group  # noqa: E402
from security import fetch_bounded_bytes  # noqa: E402
from sources import kpop_radar, sns_selcas, youtube_stages  # noqa: E402


def _section(title):
    print(f"\n=== {title} ===")


def main():
    failures = []

    # 1) YouTube Music Show & Stage RSS channels
    _section("1. YouTube Stages RSS (6 canais)")
    for ch in youtube_stages.STAGE_CHANNELS:
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={ch['channel_id']}"
        t0 = time.perf_counter()
        try:
            raw = fetch_bounded_bytes(url, headers=youtube_stages.HEADERS, timeout=(5, 10))
        except Exception as exc:
            raw = None
            err_txt = str(exc)
        else:
            err_txt = ""
        ms = int((time.perf_counter() - t0) * 1000)
        if not raw or b"<feed" not in raw[:400]:
            msg = f"FAIL YouTube RSS {ch['name']} ({ch['channel_id']}): {err_txt or 'vazio ou inválido'} ({ms}ms)"
            print("  ❌", msg)
            failures.append(msg)
        else:
            items = youtube_stages._fetch_channel_stages(ch, [], set(), max_age_days=14)
            print(f"  ✅ {ch['name']}: OK ({len(raw)} bytes, {len(items)} stages GG nos últimos 14d, {ms}ms)")
            for it in items[:2]:
                print(f"       • [{it.group}] {it.title[:80]} -> {it.url}")

    # 2) Selcas & Bubble ao vivo (Telegram t.me/s + Bluesky + Mastodon)
    _section("2. Selcas & Bubble ao vivo (Telegram t.me/s + Bluesky + Mastodon)")
    selcas_found_any = 0
    for grp in ("IVE", "ILLIT", "TWICE"):
        t0 = time.perf_counter()
        posts = sns_selcas.fetch_fresh_selcas(group_filter=grp, max_items=3, mark_seen=False)
        ms = int((time.perf_counter() - t0) * 1000)
        if not posts:
            print(f"  ⚠️ /selcas {grp}: 0 posts nos últimos {sns_selcas.MAX_SELCA_AGE_DAYS}d ({ms}ms)")
        else:
            selcas_found_any += len(posts)
            with_img = sum(1 for p in posts if p.get("image_url"))
            print(f"  ✅ /selcas {grp}: {len(posts)} post(s) ({with_img} com foto direta, via {posts[0].get('subreddit')}, {ms}ms)")
            print(f"       • {posts[0]['title'][:85]} | img={bool(posts[0].get('image_url'))}")
    if selcas_found_any == 0:
        failures.append("FAIL /selcas não retornou nenhum post em nenhum grupo testado (IVE, TWICE, aespa)")

    # 3) Radar RSS Feeds
    _section("3. Radar RSS Feeds (Soompi, Allkpop, Kpopmap, NME, Reddit)")
    ok_feeds = 0
    for feed in kpop_radar.RADAR_FEEDS:
        t0 = time.perf_counter()
        try:
            raw = fetch_bounded_bytes(feed["url"], headers=kpop_radar.HEADERS, timeout=(5, 10))
        except Exception as exc:
            raw = None
            err_txt = str(exc)
        else:
            err_txt = ""
        ms = int((time.perf_counter() - t0) * 1000)
        if raw and (b"<rss" in raw[:500] or b"<feed" in raw[:500]):
            ok_feeds += 1
            print(f"  ✅ {feed['name']}: OK ({len(raw)} bytes, {ms}ms)")
        else:
            tag = "opcional" if feed.get("optional") else "OBRIGATÓRIO"
            print(f"  ⚠️ {feed['name']} ({tag}): {err_txt or 'bloqueado/vazio'} ({ms}ms)")
            if not feed.get("optional"):
                failures.append(f"Radar obrigatório falhou: {feed['name']}")
    if ok_feeds < 2:
        failures.append(f"Poucos feeds do Radar responderam ({ok_feeds})")

    # 4) iTunes Tracklist + Wikipedia para álbum recente (IVE EMPATHY)
    _section("4. iTunes Tracklist + Wikipedia (IVE EMPATHY)")
    tl = ai._fetch_album_tracklist_context("IVE EMPATHY")
    if tl and "Faixa 1:" in tl:
        print(f"  ✅ iTunes tracklist OK:\n{tl.strip()}")
    else:
        msg = "FAIL iTunes tracklist para IVE EMPATHY retornou vazio"
        print("  ❌", msg)
        failures.append(msg)

    wiki = ai._fetch_wikipedia_music_context("IVE EMPATHY")
    if wiki:
        print(f"  ✅ Wikipedia OK ({len(wiki)} chars)")
    else:
        print("  ⚠️ Wikipedia retornou vazio para IVE EMPATHY")

    # 5) Live Buzz (/buzz)
    _section("5. Buzz ao vivo (GG-only)")
    buzz = ai._fetch_live_gg_buzz_headlines(favorite_groups=["IVE", "ILLIT"])
    if len(buzz) >= 3:
        bad = [b for b in buzz if mentions_boy_group(b)]
        print(f"  ✅ Live Buzz: {len(buzz)} manchetes reais ({len(bad)} boy groups vazados)")
        for b in buzz[:3]:
            print(f"       {b[:95]}")
        if bad:
            failures.append(f"Boy group vazou no buzz: {bad}")
    else:
        msg = f"FAIL Live Buzz retornou poucas manchetes ({len(buzz)})"
        print("  ❌", msg)
        failures.append(msg)

    print("\n" + "=" * 60)
    if failures:
        print(f"FALHAS DETECTADAS ({len(failures)}):")
        for f in failures:
            print(" -", f)
        sys.exit(1)
    print("TODOS OS TESTES AO VIVO PASSARAM SEM FALHAS!")


if __name__ == "__main__":
    main()
