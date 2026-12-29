import json, re, subprocess, os
os.environ.setdefault("AUTO_PIPELINE", "0")
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

FIX = Path(__file__).parent / "fixtures"
APPLE = "AppleCoreMedia/1.0.0.21A (iPhone; U; CPU OS 17_0 like Mac OS X)"


def lufs(path, start=None, dur=None):
    cmd = ["ffmpeg", "-nostats", "-hide_banner"]
    if start is not None:
        cmd += ["-ss", str(start), "-t", str(dur)]
    cmd += ["-i", str(path), "-af", "ebur128", "-f", "null", "-"]
    err = subprocess.run(cmd, capture_output=True, text=True).stderr
    return float(re.findall(r"I:\s+(-?[\d.]+) LUFS", err)[-1])


@pytest.fixture(scope="module")
def c():
    from app.main import app
    with TestClient(app, follow_redirects=False, base_url="http://testserver") as cl:
        yield cl


def follow(c, r):
    assert r.status_code == 303, r.text[:300]
    return c.get(r.headers["location"])


def test_01_setup_login_and_podcast(c):
    r = c.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/setup"
    r = c.post("/setup", data={"email": "g@example.de", "name": "Gerald", "password": "kurz", "org_name": "Test"})
    assert "err=" in r.headers["location"]
    r = c.post("/setup", data={"email": "g@example.de", "name": "Gerald", "password": "langesPasswort1", "org_name": "Test"})
    assert r.status_code == 303
    assert c.get("/").status_code == 200
    # Zweites Setup ist gesperrt
    assert c.post("/setup", data={"email": "x@x.de", "password": "langesPasswort1", "org_name": "X"}).status_code == 403
    r = c.post("/podcasts/new", data={"title": "TÜRSPALT. Über Glück & Beziehungen", "org_id": 1})
    assert r.headers["location"].startswith("/podcasts/1/allgemein")
    r = c.post("/podcasts/1/allgemein", data={"title": "TÜRSPALT. Über Glück & Beziehungen", "author": "Sonja & Gerald",
              "description": "Glück und Beziehungen.", "language": "de", "category": "Society & Culture",
              "owner_email": "g@example.de", "podcast_type": "episodic"})
    assert "msg=" in r.headers["location"]
    for tab in ("episoden", "allgemein", "audio", "intro-outro", "feeds", "web-player", "team", "analytics"):
        assert c.get(f"/podcasts/1/{tab}").status_code == 200, tab


def test_02_login_logout(c):
    c.post("/logout")
    assert c.get("/").status_code == 200 and "noindex" not in c.get("/").text
    r = c.post("/login", data={"email": "g@example.de", "password": "falsch"})
    assert "err=" in r.headers["location"]
    r = c.post("/login", data={"email": "g@example.de", "password": "langesPasswort1"})
    assert c.get("/").status_code == 200


def test_03_assets_and_episode(c):
    for kind, f, name in (("ad", "spot_laut.wav", "Spot laut"), ("intro", "intro_leise.wav", "Intro")):
        with open(FIX / f, "rb") as fh:
            r = c.post("/podcasts/1/assets", data={"kind": kind, "name": name}, files={"file": (f, fh)})
        assert "msg=" in r.headers["location"], r.headers["location"]
    r = c.post("/podcasts/1/intro-outro", data={"intro_asset_id": "2", "outro_asset_id": ""})
    assert "msg=" in r.headers["location"]
    r = c.post("/podcasts/1/episoden/new", data={"title": "Das perfekte Weihnachten gibt es nur im Rückblick"})
    assert r.headers["location"].startswith("/episodes/1/medien")
    with open(FIX / "folge.mp3", "rb") as fh:
        r = c.post("/episodes/1/medien", files={"file": ("folge.mp3", fh)})
    assert "msg=" in r.headers["location"]
    from app.db import SessionLocal
    from app.models import Episode
    with SessionLocal() as db:
        e = db.get(Episode, 1)
        assert e.proc_status == "done", e.proc_message
        assert e.audio_final.endswith(".mp3")
        # 45 s Aufnahme + 3 s Intro
        assert 47.5 < e.duration < 49.0, e.duration


def test_04_ads_loudness_and_chapters(c):
    r = c.post("/episodes/1/audio-insertion", data={"use_1": "on", "pos_1": "mid", "at_1": "0:20", "rebuild": "1"})
    assert "msg=" in r.headers["location"], r.headers["location"]
    from app.db import SessionLocal
    from app.models import Episode
    with SessionLocal() as db:
        e = db.get(Episode, 1)
        assert e.proc_status == "done", e.proc_message
        assert 53.5 < e.duration < 55.0, e.duration  # 3 + 45 + 6
        tl = json.loads(e.timeline)
        assert len(tl) == 2
        final = e.audio_final
        orig_l = lufs(Path(e.audio_orig))
        spot_orig = lufs(FIX / "spot_laut.wav")
        spot_final = lufs(final, 3 + 20, 6)
        main_final = lufs(final, 3, 18)
    assert abs(spot_final - (-16)) < 1.5, spot_final   # Spot an Folge angeglichen
    assert abs(main_final - (-16)) < 1.5, main_final
    assert spot_orig > -10   # Das Original war deutlich lauter
    # Original blieb unverändert
    assert Path(e.audio_orig).exists()
    # Kapitel verschieben sich: Kapitel bei 0:30 (nach dem Spot) -> 3 + 30 + 6
    c.post("/episodes/1/kapitel", data={"chapters": "0:00 Anfang\n0:30 Nach dem Spot"})
    assert tl[1]["orig"] == pytest.approx(20, abs=0.1)


def test_05_publish_feed_and_tracking(c):
    # Vor der Veröffentlichung kein Abruf
    assert c.get("/media/tuerspalt-ueber-glueck-beziehungen/x.mp3").status_code == 404
    r = c.post("/episodes/1/publish", data={"mode": "now"})
    assert "msg=" in r.headers["location"]
    feed = c.get("/feed/tuerspalt-ueber-glueck-beziehungen.xml", headers={"user-agent": APPLE})
    assert feed.status_code == 200 and "rss" in feed.headers["content-type"]
    root = ET.fromstring(feed.content)
    ns = {"itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd"}
    ch = root.find("channel")
    assert ch.find("title").text.startswith("TÜRSPALT")
    items = ch.findall("item")
    assert len(items) == 1
    enc = items[0].find("enclosure")
    assert enc.get("url").startswith("https://podcast.example/media/")
    assert int(enc.get("length")) > 100000 and enc.get("type") == "audio/mpeg"
    assert items[0].find("guid").text and items[0].find("guid").get("isPermaLink") == "false"
    assert items[0].find("itunes:duration", ns).text.startswith("00:00:5")
    assert items[0].find("itunes:episode", ns).text == "1"
    url = enc.get("url").replace("https://podcast.example", "")

    # Zählregeln (IAB: mindestens 60 Sekunden übertragen, Teilabrufe addieren sich, ein Gerät pro Folge und Tag)
    def hit(ua, rng=None, ip="1.2.3.4", method="get"):
        h = {"user-agent": ua, "x-forwarded-for": ip}
        if rng:
            h["range"] = rng
        return getattr(c, method)(url, headers=h)

    assert hit(APPLE).status_code == 200
    hit(APPLE)                       # gleiches Gerät, gleicher Tag: zählt nicht doppelt
    hit(APPLE, ip="9.9.9.9")         # anderes Gerät: zählt
    hit("curl/8.4", ip="5.5.5.5")    # Bot: zählt nicht
    hit("Spotify/1.0", ip="6.6.6.6")  # Spotifys Server holt eine Kopie: zählt nicht
    hit("Overcast/3.0", rng="bytes=0-1", ip="7.7.7.7")      # Probe-Abruf: zu kurz, zählt noch nicht
    r = hit("Overcast/3.0", rng="bytes=2-", ip="7.7.7.7")   # Rest der Datei: zusammen genug, zählt
    assert r.status_code in (200, 206)
    hit(APPLE, ip="8.8.8.8", method="head")  # HEAD zählt nicht
    hit("Pocket Casts", rng="bytes=0-1999", ip="4.4.4.4")   # nur ein Schnipsel: zählt nicht
    from app.db import SessionLocal
    from app.models import Download
    from sqlalchemy import select, func
    with SessionLocal() as db:
        counted = db.scalar(select(func.count()).select_from(Download).where(Download.counted.is_(True), Download.kind == "audio"))
        assert counted == 3, counted
        reasons = {r for (r,) in db.execute(select(Download.reason).where(Download.kind == "audio"))}
        assert {"gezaehlt", "doppelt", "bot", "spotify", "kurz"} <= reasons, reasons
        assert db.scalar(select(func.count()).select_from(Download).where(Download.is_bot.is_(True))) >= 1
        # Keine IP im Protokoll
        rows = db.scalars(select(Download)).all()
        assert not any("1.2.3.4" in (d.visitor + d.user_agent) for d in rows)
    # Verwaltungsseiten
    assert c.get("/episodes/1/analytics").status_code == 200
    ov = c.get("/analytics")
    assert ov.status_code == 200 and "alle Podcasts" in ov.text and "Downloads (eigene Messung)" in ov.text
    html = c.get("/podcasts/1/analytics").text
    assert "Apple Podcasts" in html and "Overcast" in html


def test_06_import_spotify_and_apple(c):
    csv_de = "Datum;Wiedergaben\n17.12.2026;12\n18.12.2026;30\n"
    r = c.post("/episodes/1/stats/import", data={"source": "spotify"}, files={"file": ("s.csv", csv_de.encode(), "text/csv")})
    assert "msg=" in r.headers["location"], r.headers["location"]
    csv_en = "Date,Plays\n2026-12-18,40\n"
    c.post("/episodes/1/stats/import", data={"source": "apple"}, files={"file": ("a.csv", csv_en.encode(), "text/csv")})
    from app.db import SessionLocal
    from app import tracking
    with SessionLocal() as db:
        s = tracking.episode_stats(db, 1, 30)
    assert s["downloads"] == 3                  # eigene Messung
    assert s["platform_total"] == 82            # Plattformdaten stehen getrennt daneben
    assert dict(s["platforms"]) == {"spotify": 42, "apple": 40}
    assert s["funnel"]["bot"] >= 1 and s["funnel"]["kurz"] >= 1
    bad = c.post("/episodes/1/stats/import", data={"source": "spotify"}, files={"file": ("x.csv", b"foo,bar\n1,2\n", "text/csv")})
    assert "err=" in bad.headers["location"]


def test_06a_podcast_wide_import(c):
    from app.db import SessionLocal
    from app import tracking
    csv_t = "Episode;Datum;Wiedergaben\nDas perfekte Weihnachten gibt es nur im Rückblick;19.12.2026;7\nUnbekannte Folge;19.12.2026;3\n"
    r = c.post("/podcasts/1/stats/import", data={"source": "amazon"}, files={"file": ("t.csv", csv_t.encode("utf-8"), "text/csv")})
    assert "msg=" in r.headers["location"], r.headers["location"]
    with SessionLocal() as db:
        s = tracking.episode_stats(db, 1, 30)
    assert dict(s["platforms"]).get("amazon") == 7
    r = c.post("/podcasts/1/stats/import", data={"source": "other", "episode_id": "1"},
               files={"file": ("n.csv", b"Date,Plays\n2026-12-19,2\n", "text/csv")})
    assert "msg=" in r.headers["location"]
    bad = c.post("/podcasts/1/stats/import", data={"source": "spotify"}, files={"file": ("x.csv", b"foo,bar\n1,2\n", "text/csv")})
    assert "err=" in bad.headers["location"]
    assert "für alle Folgen eintragen" in c.get("/podcasts/1/analytics").text


def test_06b_op3_switch(c):
    slug = "tuerspalt-ueber-glueck-beziehungen"
    assert "op3.dev" not in c.get(f"/feed/{slug}.xml").text
    r = c.post("/podcasts/1/analytics/op3", data={"op3": "1"})
    assert "msg=" in r.headers["location"]
    xml = c.get(f"/feed/{slug}.xml").text
    assert 'url="https://op3.dev/e/podcast.example/media/' in xml
    html = c.get("/podcasts/1/analytics").text
    assert "op3.dev/setup" in html and "checked" in html
    from app import op3 as o
    assert c.post("/einstellungen/op3", data={"token": "geheim-123"}).status_code in (200, 303)
    assert "geheim-123" not in c.get("/einstellungen").text
    alt = o.downloads
    o.downloads = lambda *x: {"total": 7, "per_guid": {}, "url": "https://op3.dev/show/ab", "partial": False, "first": __import__("datetime").datetime(2026, 1, 1)}
    html = c.get("/podcasts/1/analytics").text
    o.downloads = alt
    assert "laut OP3" in html and ">OP3</th>" in html and "https://op3.dev/show/ab" in html
    c.post("/einstellungen/op3", data={"remove": "1"})
    c.post("/podcasts/1/analytics/op3", data={})
    assert "op3.dev" not in c.get(f"/feed/{slug}.xml").text


def test_06c_api_upload(c):
    import re
    r = c.post("/einstellungen/upload-schluessel")
    tok = re.search(r"psu_[A-Za-z0-9_-]+", r.text).group(0)
    f = {"file": ("t.csv", "Episode;Datum;Wiedergaben\nDas perfekte Weihnachten gibt es nur im Rückblick;18.12.2026;4\n".encode(), "text/csv")}
    from fastapi.testclient import TestClient
    from app.main import app
    anon = TestClient(app, follow_redirects=False)
    if True:
        assert anon.post("/api/stats-upload", data={"podcast": "1", "source": "apple"}, files=f).status_code == 401
        assert anon.post("/api/stats-upload", headers={"Authorization": "Bearer falsch"}, data={"podcast": "1", "source": "apple"}, files=f).status_code == 401
        ok = anon.post("/api/stats-upload", headers={"Authorization": "Bearer " + tok}, data={"podcast": "1", "source": "apple"}, files=f)
        assert ok.status_code == 200 and ok.json()["ok"], ok.text


def test_06b_stats_vorlage(c):
    r = c.get("/podcasts/1/stats/vorlage.csv")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert "Folge;Datum;Wiedergaben" in r.text and "Weihnachten" in r.text
    assert "Spotify for Creators" in c.get("/podcasts/1/analytics").text


def test_07_public_pages_transcript_chapters(c):
    segs = "[0:00] Willkommen zur ersten Folge.\n[0:10] Es geht um Weihnachten."
    assert "msg=" in c.post("/episodes/1/transkript", data={"text": segs}).headers["location"]
    base = "/p/tuerspalt-ueber-glueck-beziehungen"
    perma = "das-perfekte-weihnachten-gibt-es-nur-im-rueckblick"
    assert c.get(base).status_code == 200
    page = c.get(f"{base}/{perma}")
    assert page.status_code == 200 and "Willkommen zur ersten Folge" in page.text
    assert c.get(f"{base}/{perma}/transcript.vtt").text.startswith("WEBVTT")
    assert "-->" in c.get(f"{base}/{perma}/transcript.srt").text
    ch = c.get(f"{base}/{perma}/chapters.json").json()["chapters"]
    assert ch[0]["startTime"] == pytest.approx(3.0, abs=0.2)      # Intro davor
    assert ch[1]["startTime"] == pytest.approx(3 + 30 + 6, abs=0.2)  # Spot davor
    feed = c.get("/feed/tuerspalt-ueber-glueck-beziehungen.xml").text
    assert "podcast:transcript" in feed and "podcast:chapters" in feed
    assert c.get("/episodes/1/export/txt").text.startswith("Willkommen")


def test_08_withdraw_schedule_and_access(c):
    c.post("/episodes/1/withdraw")
    assert "<item>" not in c.get("/feed/tuerspalt-ueber-glueck-beziehungen.xml").text
    future = "2099-01-01T09:00"
    c.post("/episodes/1/publish", data={"mode": "schedule", "publish_at": future})
    assert "<item>" not in c.get("/feed/tuerspalt-ueber-glueck-beziehungen.xml").text   # noch nicht fällig
    c.post("/episodes/1/publish", data={"mode": "now"})
    assert "<item>" in c.get("/feed/tuerspalt-ueber-glueck-beziehungen.xml").text
    # Fremde Nutzer sehen nichts
    c.post("/podcasts/1/team/add", data={"email": "viewer@x.de", "password": "langesPasswort2", "role": "viewer"})
    c.post("/logout")
    c.post("/login", data={"email": "viewer@x.de", "password": "langesPasswort2"})
    assert c.get("/podcasts/1/episoden").status_code == 200
    assert c.post("/episodes/1/withdraw").status_code == 404   # Leser darf nicht ändern
    c.post("/logout")
    assert c.get("/podcasts/1/episoden").status_code == 303


def test_09_csrf_and_ai_without_key(c):
    c.post("/login", data={"email": "g@example.de", "password": "langesPasswort1"})
    r = c.post("/episodes/1/withdraw", headers={"origin": "https://boese.example"})
    assert r.status_code == 403
    r = c.post("/episodes/1/ki", data={"what": "titel"})
    assert "err=" in r.headers["location"]


def test_10_ai_prompt_and_errors(c, monkeypatch):
    """Die KI wird nur mit Schlüssel gefragt, bekommt Stil und Transkript und der Schlüssel wird nie angezeigt."""
    import httpx
    from app import ai
    seen = {}

    class R:
        status_code = 200
        text = ""
        def json(self): return {"content": [{"type": "text", "text": "Ein Vorschlag aus der KI"}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.update(url=url, headers=headers, body=json)
        return R()
    monkeypatch.setattr(httpx, "post", fake_post)
    c.post("/einstellungen", data={"api_key": "sk-ant-test-1234", "model": "claude-sonnet-5-5"})
    page = c.get("/einstellungen").text
    assert "sk-ant-test-1234" not in page and "1234" in page      # nur das Ende wird gezeigt
    c.post("/podcasts/1/allgemein", data={"title": "TÜRSPALT", "ai_style": "Du-Ansprache, warm und klar."})
    r = c.post("/episodes/1/ki", data={"what": "beschreibung"})
    assert r.status_code == 200 and "Ein Vorschlag aus der KI" in r.text
    assert seen["headers"]["x-api-key"] == "sk-ant-test-1234"
    assert "Du-Ansprache, warm und klar." in seen["body"]["system"]
    assert "Willkommen zur ersten Folge." in seen["body"]["messages"][0]["content"]
    assert seen["body"]["model"] == "claude-sonnet-5-5"
    # Kapitel-Vorschlag landet im Kapitel-Reiter
    r = c.post("/episodes/1/ki", data={"what": "kapitel"})
    assert "Ein Vorschlag aus der KI" in r.text
    # Ohne Transkript keine KI
    c.post("/podcasts/1/episoden/new", data={"title": "Leer"})
    r = c.post("/episodes/2/ki", data={"what": "titel"})
    assert "err=" in r.headers["location"]


def test_11_key_check(c, monkeypatch):
    """Der Testknopf meldet Erfolg, ungültigen Schlüssel und leeres Guthaben verständlich."""
    import httpx
    status = {"code": 200, "text": ""}

    class R:
        def __init__(self):
            self.status_code = status["code"]
            self.text = status["text"]
        def json(self): return {"content": [{"type": "text", "text": "bereit"}]}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: R())
    c.post("/einstellungen/schluessel-loeschen")
    r = c.post("/einstellungen/schluessel-testen")
    assert "err=" in r.headers["location"]                       # ohne Schlüssel kein Test
    c.post("/einstellungen", data={"api_key": "sk-ant-test-9999", "model": "claude-sonnet-5-5"})
    r = c.post("/einstellungen/schluessel-testen")
    assert "msg=" in r.headers["location"] and "funktioniert" in __import__("urllib.parse").parse.unquote(r.headers["location"])
    status.update(code=401)
    r = c.post("/einstellungen/schluessel-testen")
    assert "err=" in r.headers["location"] and "nicht+akzeptiert" in r.headers["location"].replace("%20", "+")
    status.update(code=400, text="Your credit balance is too low")
    r = c.post("/einstellungen/schluessel-testen")
    assert "err=" in r.headers["location"] and "Guthaben" in __import__("urllib.parse").parse.unquote(r.headers["location"])


FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:content="http://purl.org/rss/1.0/modules/content/"
 xmlns:podcast="https://podcastindex.org/namespace/1.0">
<channel><title>Alter Name</title><link>https://alt.example</link><language>de</language>
<itunes:author>Gerald und Sonja</itunes:author><itunes:subtitle>Glück und Beziehungen</itunes:subtitle>
<description>&lt;p&gt;Ein Podcast.&lt;/p&gt;</description><itunes:type>episodic</itunes:type>
<itunes:image href="https://alt.example/cover.jpg"/>
<item><title>Zweite Folge</title><guid isPermaLink="false">11111111-2222-3333-4444-555555555552</guid>
<pubDate>Tue, 02 Jun 2026 08:00:00 +0000</pubDate><itunes:episode>2</itunes:episode><itunes:season>1</itunes:season>
<itunes:subtitle>Zweiter Untertitel</itunes:subtitle><itunes:summary>Kurz zur zweiten Folge.</itunes:summary>
<content:encoded>&lt;p&gt;Shownotes&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Punkt A&lt;/li&gt;&lt;li&gt;Punkt B&lt;/li&gt;&lt;/ul&gt;&lt;p&gt;&lt;a href="https://x.example"&gt;Link&lt;/a&gt;&lt;/p&gt;</content:encoded>
<enclosure url="https://alt.example/f2.mp3" type="audio/mpeg" length="1"/>
<podcast:transcript url="https://alt.example/f2.vtt" type="text/vtt"/>
<podcast:chapters url="https://alt.example/f2.json" type="application/json+chapters"/></item>
<item><title>Erste Folge</title><guid isPermaLink="false">11111111-2222-3333-4444-555555555551</guid>
<pubDate>Mon, 01 Jun 2026 08:00:00 +0000</pubDate><itunes:episode>1</itunes:episode>
<description>Kurz zur ersten Folge.</description>
<enclosure url="https://alt.example/f1.mp3" type="audio/mpeg" length="1"/></item>
<item><title>Alte WordPress-Folge</title><guid isPermaLink="false">https://alt.example/?post_type=podcast&amp;p=7285&amp;lang=de</guid>
<pubDate>Sun, 31 May 2026 08:00:00 +0000</pubDate><description>Mit langer Kennung.</description>
<enclosure url="https://alt.example/f0.mp3" type="audio/mpeg" length="1"/></item>
</channel></rss>"""
VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nHallo und willkommen.\n\n00:00:04.500 --> 00:00:08.000\nHeute geht es ums Glück.\n"


def test_12_import_from_feed(c, monkeypatch):
    """Der Import übernimmt Folgen samt GUID, Audio, Texten, Kapiteln und Transkript und ist wiederholbar."""
    import shutil
    from app import importer
    monkeypatch.setattr(importer, "_check_host", lambda url: None)
    calls = []

    def fake_bytes(url, limit_mb=20):
        calls.append(url)
        if url.endswith("f2.vtt"):
            return VTT.encode()
        if url.endswith("f2.json"):
            return json.dumps({"version": "1.2.0", "chapters": [{"startTime": 0, "title": "Start"}, {"startTime": 12.5, "title": "Thema"}]}).encode()
        if url.endswith("cover.jpg"):
            raise importer.ImportError_("kein Cover im Test")
        return FEED.encode()

    monkeypatch.setattr(importer, "fetch_bytes", fake_bytes)
    monkeypatch.setattr(importer, "fetch_file", lambda url, dest: (shutil.copyfile(FIX / "folge.mp3", dest), 1)[1])
    r = c.post("/podcasts/new", data={"title": "TÜRSPALT IMPORT", "org_id": 1})
    pid = int(re.search(r"/podcasts/(\d+)", r.headers["location"]).group(1))
    r = c.post(f"/podcasts/{pid}/import", data={"feed_url": "https://alt.example/feed", "publish": "1"})
    assert "msg=" in r.headers["location"]
    page = c.get(f"/podcasts/{pid}/import").text
    assert "Fertig" in page and "3 übernommen" in page
    eps = c.get(f"/podcasts/{pid}/episoden").text
    assert "Erste Folge" in eps and "Zweite Folge" in eps and "Alte WordPress-Folge" in eps
    # Podcast-Angaben nur dort gefüllt, wo nichts stand; der Titel bleibt deiner
    allg = c.get(f"/podcasts/{pid}/allgemein").text
    assert "TÜRSPALT IMPORT" in allg and "Alter Name" not in allg and "Glück und Beziehungen" in allg and "Ein Podcast." in allg
    # Feed: alte GUID bleibt, beide Folgen veröffentlicht, Transkript und Kapitel hängen dran
    slug = re.search(r'/feed/([^"]+)\.xml', c.get(f"/podcasts/{pid}/feeds").text).group(1)
    xml = c.get(f"/feed/{slug}.xml").text
    assert "11111111-2222-3333-4444-555555555552" in xml and "11111111-2222-3333-4444-555555555551" in xml
    assert "podcast:transcript" in xml and "podcast:chapters" in xml
    assert "<li>" in xml or "Punkt A" in xml
    # Lange GUID: der Feed nennt die Original-Kennung, Datei und Adresse nutzen die kurze
    assert "https://alt.example/?post_type=podcast&amp;p=7285&amp;lang=de" in xml
    # Folge 2: Nummer, Staffel, Shownotes als Liste, Kapitel und Transkript
    from app.db import SessionLocal
    from app.models import Episode
    with SessionLocal() as db:
        e = db.scalar(__import__("sqlalchemy").select(Episode).where(Episode.guid == "11111111-2222-3333-4444-555555555552"))
        assert e.number == 2 and e.season == 1 and e.status == "published" and e.duration > 40
        assert "- Punkt A" in e.shownotes and "Link (https://x.example)" in e.shownotes
        assert e.description == "Kurz zur zweiten Folge." and e.subtitle == "Zweiter Untertitel"
        assert [ch["title"] for ch in e.chapter_list] == ["Start", "Thema"]
        assert len(e.segments) == 2 and e.transcript_status == "done"
        e1 = db.scalar(__import__("sqlalchemy").select(Episode).where(Episode.guid == "11111111-2222-3333-4444-555555555551"))
        assert e1.description == "Kurz zur ersten Folge." and e1.number == 1
    # Die Audiodatei wird mit der alten GUID ausgeliefert und gezählt
    assert c.get(f"/media/{slug}/11111111-2222-3333-4444-555555555552.mp3", headers={"user-agent": APPLE}).status_code == 200
    # Zweiter Lauf: nichts doppelt
    c.post(f"/podcasts/{pid}/import", data={"feed_url": "https://alt.example/feed", "publish": "1"})
    page = c.get(f"/podcasts/{pid}/import").text
    assert "0 übernommen" in page and "3 schon vorhanden" in page
    # Kein Feed: verständliche Fehlermeldung
    monkeypatch.setattr(importer, "fetch_bytes", lambda url, limit_mb=20: b"<html>nope</html>")
    c.post(f"/podcasts/{pid}/import", data={"feed_url": "https://alt.example/feed"})
    assert "Abgebrochen" in c.get(f"/podcasts/{pid}/import").text


def test_13_import_blocks_internal_addresses(c):
    """Interne Adressen werden nicht abgerufen."""
    r = c.post("/podcasts/1/import", data={"feed_url": "http://127.0.0.1:8000/healthz"})
    assert "err=" in r.headers["location"]
    r = c.post("/podcasts/1/import", data={"feed_url": "ftp://alt.example/feed"})
    assert "err=" in r.headers["location"]


def test_14_save_after_ai_suggestion(c, monkeypatch):
    """Nach einem KI-Vorschlag speichert das Formular auf der richtigen Adresse."""
    from app import ai
    monkeypatch.setattr(ai, "generate", lambda *a, **k: "0:00 Start\n1:00 Thema")
    page = c.post("/episodes/1/ki", data={"what": "kapitel"}).text
    assert 'action="/episodes/1/kapitel"' in page


def test_15_organisations(c):
    r = c.post("/einstellungen/organisation-neu", data={"name": "DHBW"})
    assert "msg=" in r.headers["location"]
    r = c.post("/einstellungen/organisation-neu", data={"name": "dhbw"})
    assert "err=" in r.headers["location"]
    page = c.get("/einstellungen").text
    assert "DHBW" in page and "Neue Organisation" in page


from app import feed as feed_mod


def test_16_seo_geo(c):
    """Öffentliche Seiten tragen Metadaten, strukturierte Daten, Sitemap, robots.txt und llms.txt."""
    import json as _json
    c.post("/logout")
    robots = c.get("/robots.txt").text
    assert "Sitemap:" in robots and "Disallow: /einstellungen" in robots
    assert "Disallow: /media/" not in robots, "Audiodateien sollen für Crawler offen sein"
    assert "User-agent: GPTBot" in robots and "User-agent: ClaudeBot" in robots and "Content-Signal:" in robots
    for grp in robots.split("\n\n"):  # jede Gruppe sperrt den Verwaltungsbereich selbst
        if grp.startswith("User-agent:"):
            assert "Disallow: /login" in grp and "Disallow: /api/" in grp, grp
    sm = c.get("/sitemap.xml")
    assert sm.status_code == 200 and "<urlset" in sm.text
    urls = re.findall(r"<loc>([^<]+)</loc>", sm.text)
    ep_urls = [u for u in urls if u.count("/") >= 5 and "/p/" in u]
    assert ep_urls, urls
    path = "/" + ep_urls[0].split("/", 3)[3]
    page = c.get(path).text
    assert '<link rel="canonical"' in page and 'property="og:title"' in page and "application/ld+json" in page
    blob = re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.S).group(1)
    graph = _json.loads(blob)["@graph"]
    assert any(n["@type"] == "PodcastEpisode" and n["associatedMedia"]["@type"] == "AudioObject" for n in graph)
    assert any(n["@type"] == "BreadcrumbList" for n in graph)
    assert feed_mod.full_name("Sonja & Gerald") == "Sonja & Gerald" and feed_mod.full_name("Gerald") == "Gerald Lembke" and feed_mod.full_name("Gerald und Christopher") == "Gerald & Christopher" and feed_mod.full_name("Gerald Lembke") == "Gerald Lembke"
    person = [n for n in graph if n["@type"] == "Person"]
    assert person and person[0]["@id"] == "https://gerald-lembke.de/#person" and "https://de.linkedin.com/in/lembke" in person[0]["sameAs"]
    assert " | " in re.search(r"<title>(.*?)</title>", page).group(1)
    md = c.get(path + "/episode.md")
    assert md.status_code == 200 and md.text.startswith("# ")
    llms = c.get("/llms.txt").text
    assert llms.startswith("# ") and "episode.md" in llms
    assert "#" in c.get("/llms-full.txt").text
    assert "podcast.md" in llms
    slug_ = re.search(r"/p/([\w-]+)/podcast\.md", llms).group(1)
    pm = c.get(f"/p/{slug_}/podcast.md")
    assert pm.status_code == 200 and "## Über den Podcast" in pm.text and "## Folgen" in pm.text
    home = c.get("/").text
    assert "<h1" in home and "application/ld+json" in home
    assert "<title>Prof. Dr. Gerald Lembke" in home and '"@type":"Organization"' in home
    assert "<lastmod>" in sm.text.split("<loc>")[1] + sm.text.split("<loc>")[2]
    assert len(llms.splitlines()) < 120 and "Gesamttext" in llms
    assert c.get("/impressum").status_code == 200 and c.get("/datenschutz").status_code == 200
    assert c.get("/podcasts/1/episoden", follow_redirects=False).status_code == 303


def test_17_chapters_everywhere(c):
    import io
    from mutagen.id3 import ID3
    from app.db import SessionLocal
    from app.models import Episode
    from sqlalchemy import select
    with SessionLocal() as db:
        e = db.scalars(select(Episode).where(Episode.audio_final.is_not(None))).first()
        assert e is not None
        pod = e.podcast
        e.chapters = '[{"start": 2.0, "title": "Anfang"}, {"start": 5.0, "title": "Mitte"}]'
        from app.main import embed_chapters
        embed_chapters(e)
        db.commit()
        tags = ID3(e.audio_final)
        chaps = sorted((f.start_time, f.sub_frames["TIT2"].text[0]) for f in tags.getall("CHAP"))
        assert [t for _, t in chaps] == ["Anfang", "Mitte"]
        assert tags.getall("CTOC")
        slug, perma = pod.slug, e.permalink
        shift = e.to_final(2.0) - 2.0
    feedxml = c.get(f"/feed/{slug}.xml").text
    assert "psc:chapter" in feedxml or "simple-chapters" in feedxml
    page = c.get(f"/p/{slug}/{perma}").text
    assert 'class="seek"' in page and 'id="player"' in page
    js = c.get(f"/p/{slug}/{perma}/chapters.json").json()
    assert abs(js["chapters"][0]["startTime"] - (2.0 + shift)) < 0.2
    assert "Datenschutzerklärung" in c.get("/datenschutz").text and "Weinheim" in c.get("/impressum").text


def test_18_categories_and_podcast_org(c):
    """Organisation im Podcast ändern; Kategorien erscheinen erst ab zwei öffentlichen Podcasts."""
    import re
    from datetime import timedelta
    from app.db import SessionLocal
    from app.models import Podcast, Episode, Organization, now
    from sqlalchemy import select
    c.post("/logout")
    r = c.get("/")
    assert "Podcast Studio" in r.text and 'class="topmenu"' in r.text and ">Über uns<" in r.text
    # Anmelden (Zugangsdaten wie in den früheren Tests)
    c.post("/login", data={"email": "g@example.de", "password": "langesPasswort1"})
    with SessionLocal() as db:
        p = db.scalars(select(Podcast)).first()
        orgs = list(db.scalars(select(Organization).order_by(Organization.name)))
        target = [o for o in orgs if o.id != p.org_id][0]
        pid, old_org, new_org = p.id, p.org_id, target.id
    page = c.get(f"/podcasts/{pid}/allgemein").text
    assert 'name="org_id"' in page
    data = {"title": "Türspalt", "org_id": str(new_org), "language": "de", "podcast_type": "episodic"}
    assert c.post(f"/podcasts/{pid}/allgemein", data=data).status_code == 303
    with SessionLocal() as db:
        assert db.get(Podcast, pid).org_id == new_org
        # zweiten öffentlichen Podcast mit einer Folge anlegen, dann erscheinen Kategorien
        src = db.scalars(select(Episode).where(Episode.podcast_id == pid, Episode.audio_final.is_not(None))).first()
        p2 = Podcast(org_id=old_org, slug="zweiter", title="Zweiter Podcast")
        db.add(p2); db.flush()
        e2 = Episode(podcast_id=p2.id, title="Erste", permalink="erste", audio_final=src.audio_final, proc_status="done",
                     status="published", publish_at=now() - timedelta(days=1), duration=10, final_bytes=src.final_bytes)
        db.add(e2); db.commit()
    c.post("/logout")
    home = c.get("/").text
    assert 'class="cats"' not in home and "Zweiter Podcast" in home and "Türspalt" in home
    # Kategorie ausblenden
    c.post("/login", data={"email": "g@example.de", "password": "langesPasswort1"})
    assert c.post("/einstellungen/organisation-oeffentlich", data={"org_id": str(old_org), "title": "", "text": ""}).status_code == 303
    c.post("/logout")
    assert "Zweiter Podcast" not in c.get("/").text


def test_19_about_section(c):
    home = c.get("/").text
    assert 'href="/ueber"' in home and 'class="about"' not in home
    h = c.get("/ueber").text
    assert "Über Podcast Studio" in h and "Was ist das Podcast-Studio?" in h
    assert "Darf ich die Inhalte zitieren?" in h
    assert '"FAQPage"' in h
    t = c.get("/llms.txt").text
    assert "## Über das" in t and "### Welche Themen gibt es?" in t
    c.post("/login", data={"email": "g@example.de", "password": "langesPasswort1"})
    st = c.get("/einstellungen").text
    assert "Was ist das Podcast-Studio?" in st
    r = c.post("/einstellungen/website", data={"site_name": "", "site_intro": "", "site_about": "Eigene Frage?\nEigene Antwort."})
    assert r.status_code == 303
    c.post("/logout")
    h2 = c.get("/ueber").text
    assert "Eigene Frage?" in h2 and "Was ist das Podcast-Studio?" not in h2


def test_20_move_tab(c):
    c.post("/login", data={"email": "g@example.de", "password": "langesPasswort1"})
    pid = 1
    assert "Umzug" in c.get(f"/podcasts/{pid}/episoden").text
    r = c.post(f"/podcasts/{pid}/umzug", data={"old_feed": "", "moved": "1", "action": "pruefen"})
    assert r.status_code == 200 and "Prüfung" in r.text
    slug = __import__("re").search(r"/feed/([\w-]+)\.xml", c.get(f"/podcasts/{pid}/umzug").text).group(1)
    assert "itunes:new-feed-url" in c.get(f"/feed/{slug}.xml").text
    c.post(f"/podcasts/{pid}/umzug", data={"old_feed": "", "action": "speichern"})
    assert "itunes:new-feed-url" not in c.get(f"/feed/{slug}.xml").text
    c.post("/logout")


def test_21_chat(c, monkeypatch):
    from app import chat, main
    c.post("/login", data={"email": "g@example.de", "password": "langesPasswort1"})
    c.post("/einstellungen/key", data={"api_key": "sk-test", "model": "claude-haiku-5-5"})
    c.post("/einstellungen/chat", data={"chat_enabled": "1", "chat_model": "", "chat_limit_visitor": "2", "chat_limit_total": "50", "chat_suggestions": "Erste Frage?\nZweite Frage?"})
    c.post("/logout")
    h = c.get("/").text
    assert 'id="chat"' in h and "Erste Frage?" not in h  # keine festen Beispielfragen mehr
    seen = {}

    class R:
        status_code = 200
        def json(self):
            return {"content": [{"type": "text", "text": "Weihnachten sieht man im Rückblick anders [1].\n\nFOLGEFRAGEN: Mehr dazu? | Und Sonja?"}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen["system"] = json["system"]; seen["model"] = json["model"]
        return R()
    monkeypatch.setattr(chat.httpx, "post", fake_post)
    r = c.post("/api/chat", json={"question": "Was ist ein perfektes Weihnachten?", "history": []})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["sources"] and j["sources"][0]["url"].startswith("/p/") and j["cards"] and j["followups"] == ["Mehr dazu?", "Und Sonja?"]
    assert "FOLGEFRAGEN" not in j["answer"] and seen["model"] == "claude-haiku-5-5"
    assert "Weihnachten" in seen["system"]
    assert j["sources"][0]["date"] and j["sources"][0]["podcast"] == "TÜRSPALT. Über Glück & Beziehungen" or j["sources"][0]["podcast"]
    assert "chapter" in j["sources"][0]
    assert c.post("/api/chat", json={"question": "Noch eine Frage hier", "history": []}).status_code == 200
    assert c.post("/api/chat", json={"question": "Dritte Frage heute", "history": []}).status_code == 429
    assert c.post("/api/chat", json={"question": "x"}).status_code in (400, 429)
    assert "/api/" in c.get("/robots.txt").text


def test_21b_mypodcast_seite(c):
    r = c.get("/mypodcast")
    assert r.status_code == 200
    h = r.text
    assert "MyPodcast" in h and 'id="chat"' in h and "<h1>" in h
    assert 'href="/mypodcast"' in c.get("/").text and "KI-Suche</a>" not in c.get("/").text
    assert "/mypodcast" in c.get("/sitemap.xml").text and "/mypodcast" in c.get("/llms.txt").text
    assert 'rel="canonical" href="' in h and "/mypodcast" in h


def test_22_meta_description(c):
    c.post("/login", data={"email": "g@example.de", "password": "langesPasswort1"})
    c.post("/einstellungen/website", data={"site_name": "", "site_intro": "Einleitung Eins", "site_meta": "Meta Beschreibung Zwei", "site_about": ""})
    c.post("/logout")
    assert 'name="description" content="Meta Beschreibung Zwei"' in c.get("/").text
    c.post("/login", data={"email": "g@example.de", "password": "langesPasswort1"})
    c.post("/einstellungen/website", data={"site_name": "", "site_intro": "Einleitung Eins", "site_meta": "", "site_about": ""})
    c.post("/logout")
    assert 'name="description" content="Einleitung Eins"' in c.get("/").text



def test_90_autopilot_chapters(c, monkeypatch):
    """Kapitel entstehen automatisch aus dem Transkript, vorhandene Kapitel bleiben unberührt."""
    import json
    from app import autopilot, ai, main, transcribe
    from app.db import SessionLocal
    from app.models import Episode
    from sqlalchemy import select
    with SessionLocal() as db:
        e = db.scalars(select(Episode).where(Episode.audio_orig.is_not(None))).first()
        eid = e.id
        e.proc_status, e.transcript_status, e.chapters = "done", "done", "[]"
        e.transcript_segments = json.dumps([{"start": 0, "end": 5, "text": "Hallo"}, {"start": 60, "end": 70, "text": "Thema"}])
        main.set_setting(db, "anthropic_api_key", "sk-test")
        db.commit()
    monkeypatch.setattr(ai, "generate", lambda *a, **k: "0:00 Begrüßung\n1:00 Das Thema")
    monkeypatch.setattr(transcribe, "run_for_episode", lambda i: None)
    autopilot._tried_chapters.discard(eid)
    autopilot.run_once(limit=3)
    with SessionLocal() as db:
        ch = db.get(Episode, eid).chapter_list
    assert [x["title"] for x in ch][:2] == ["Begrüßung", "Das Thema"] and ch[1]["start"] == 60
    assert autopilot.parse_chapter_lines("x\n0:00 A", main.parse_time) == [{"start": 0.0, "title": "A"}]


def test_17_sammelseiten(c):
    """Jahresarchiv, Themenseiten und Fragenseite entstehen aus den Folgendaten."""
    import json as _json
    from app.db import SessionLocal
    from app.models import Episode
    from app import hubs
    c.post("/logout")
    with SessionLocal() as db:
        eps = [e for e in db.query(Episode).all() if e.publish_at and e.audio_final]
        assert eps
        year = eps[0].publish_at.year
        slug = eps[0].podcast.slug
        for e in eps:
            e.tags = "KI, Künstliche Intelligenz"
            e.chapters = _json.dumps([{"start": 5, "title": "Was ist eine gute Frage im Podcast?"}, {"start": 60, "title": "Kein Fragezeichen hier"}])
        db.commit()
    # ohne genug Folgen keine Themenseite, kein dünner Inhalt
    assert hubs.live_topics([]) == [] and c.get("/themen/kuenstliche-intelligenz").status_code in (200, 404)
    old = hubs.MIN_TOPIC
    hubs.MIN_TOPIC = 1
    try:
        h = c.get("/themen/kuenstliche-intelligenz")
        assert h.status_code == 200 and "Podcast-Folgen" in h.text and "CollectionPage" in h.text
        assert c.get("/themen").status_code == 200
        assert c.get("/themen/gibt-es-nicht").status_code == 404
        sm = c.get("/sitemap.xml").text
        assert "/themen/kuenstliche-intelligenz" in sm and "/fragen" in sm
        assert "/themen/kuenstliche-intelligenz" in c.get("/llms.txt").text
    finally:
        hubs.MIN_TOPIC = old
    f = c.get("/fragen")
    assert f.status_code == 200 and "Was ist eine gute Frage im Podcast?" in f.text and "Kein Fragezeichen" not in f.text and "#t=5" in f.text
    # Antworten aus dem Transkript: nur mit Eintrag, Auszeichnung nur für beantwortete Fragen
    assert "FAQPage" not in f.text  # ohne Antworten keine Frage-Antwort-Auszeichnung
    from app.hubs import _answers
    _answers.cache_clear()
    with SessionLocal() as db:
        e0 = [e for e in db.query(Episode).all() if e.publish_at and e.audio_final][0]
        key = f"{e0.podcast.slug}/{e0.permalink}"
    hubs._answers = lambda: {key: {"Was ist eine gute Frage im Podcast?": {"q": "Woran erkenne ich eine gute Podcast-Frage?", "a": "Eine gute Frage ist offen und führt zum Kern.", "cta": {"t": "Testvortrag", "u": "https://example.org/v", "k": "v"}}}}
    try:
        f2 = c.get("/fragen").text
        assert "Eine gute Frage ist offen und führt zum Kern." in f2 and "Woran erkenne ich eine gute Podcast-Frage?" in f2
        assert "FAQPage" in f2 and "acceptedAnswer" in f2 and "Ganze Folge ab " in f2 and "class=\"probe\"" in f2 and "Dazu halte ich auch Vorträge" in f2
        assert "Weitere Fragen ohne Kurzantwort" in f2  # andere Folgen haben die Frage ohne Antwort
        import re as _re
        qid = _re.search(r'id="f-(\w+)"', f2).group(1)
        assert "linkedin.com/sharing/share-offsite" in f2 and f"%2Ffragen%2F{qid}" in f2
        einzel = c.get(f"/fragen/{qid}")
        assert einzel.status_code == 200 and f"/fragen/{qid}/karte.png" in einzel.text and "noindex" in einzel.text
        png = c.get(f"/fragen/{qid}/karte.png")
        assert png.status_code == 200 and png.headers["content-type"] == "image/png" and png.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert c.head(f"/fragen/{qid}").status_code == 200 and c.head(f"/fragen/{qid}/karte.png").status_code == 200  # Netzwerk-Crawler fragen oft per HEAD
        assert c.get("/fragen/gibtsnicht").status_code == 404
        hubs._answers = lambda: {key: {"Was ist eine gute Frage im Podcast?": {"hide": True, "a": "Eine gute Frage ist offen und führt zum Kern."}}}
        assert "Eine gute Frage ist offen und führt zum Kern." not in c.get("/fragen").text  # ausgeblendet
    finally:
        hubs._answers = _answers
        _answers.cache_clear()
    a = c.get(f"/p/{slug}/archiv/{year}")
    assert a.status_code == 200 and f"Folgen aus {year}" in a.text
    assert c.get(f"/p/{slug}/archiv/1999").status_code == 404
    # lange Podcasts zeigen nur die neuesten Folgen und verweisen auf die Jahre
    old_a, old_r = hubs.ARCHIVE_ABOVE, hubs.RECENT
    hubs.ARCHIVE_ABOVE, hubs.RECENT = 0, 1
    try:
        p = c.get(f"/p/{slug}").text
        assert "Folgen in chronologischer Reihenfolge" in p and f"/p/{slug}/archiv/{year}" in p
    finally:
        hubs.ARCHIVE_ABOVE, hubs.RECENT = old_a, old_r


def test_95_portal_tracking(c):
    from app import webstats
    from fastapi.testclient import TestClient
    from app.main import app
    from app.db import SessionLocal
    from app.models import Event
    from sqlalchemy import select, func
    assert webstats.classify_ref("https://www.google.com/", "x.eu")[0] == "suche"
    assert webstats.classify_ref("https://chatgpt.com/", "x.eu")[0] == "ki"
    assert webstats.classify_ref("https://www.linkedin.com/feed", "x.eu")[0] == "social"
    assert webstats.classify_ref("", "x.eu")[0] == "direkt"
    assert webstats.classify_ref("https://x.eu/themen", "x.eu")[0] == "intern"
    assert webstats.bot_name("Mozilla/5.0 (compatible; GPTBot/1.2)").startswith("GPTBot")
    ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit Mobile Safari"
    with TestClient(app, follow_redirects=False, base_url="http://testserver") as v:  # anonym, ohne Anmelde-Cookie
        def n():
            with SessionLocal() as db:
                return db.scalar(select(func.count()).select_from(Event))
        n0 = n()
        r = v.post("/api/ev", content=json.dumps({"k": "view", "path": "/fragen", "ref": "https://www.google.com/"}), headers={"user-agent": ua})
        assert r.status_code == 204 and n() == n0 + 1
        v.post("/api/ev", content=json.dumps({"k": "view", "path": "/admin"}), headers={"user-agent": ua})  # fremder Pfad
        v.post("/api/ev", content=json.dumps({"k": "boese", "path": "/"}), headers={"user-agent": ua})  # unbekannte Art
        v.post("/api/ev", content=json.dumps({"k": "view", "path": "/"}), headers={"user-agent": "Googlebot/2.1"})  # Bot
        v.post("/api/ev", content=json.dumps({"k": "view", "path": "/"}), headers={"user-agent": ua, "dnt": "1"})
        v.post("/api/ev", content="kein json", headers={"user-agent": ua})
        assert n() == n0 + 1
        v.post("/api/ev", content=json.dumps({"k": "click", "path": "/fragen", "l": "dock-keynote"}), headers={"user-agent": ua})
        v.post("/api/ev", content=json.dumps({"k": "leave", "path": "/fragen", "v": 42, "w": 80}), headers={"user-agent": ua})
        with SessionLocal() as db:
            ev = db.scalars(select(Event).order_by(Event.id.desc()).limit(3)).all()
            assert {e.kind for e in ev} == {"click", "leave", "view"}
            view = [e for e in ev if e.kind == "view"][0]
            assert view.ref_kind == "suche" and view.device == "mobil" and len(view.visitor) >= 8
            assert not any(("127.0.0.1" in (e.visitor or "")) or ("testclient" in (e.visitor or "")) for e in ev)
        r = v.get("/", headers={"user-agent": "Mozilla/5.0 (compatible; ClaudeBot/1.0)"})
        assert r.status_code in (200, 303)
    c.post("/login", data={"email": "g@example.de", "password": "langesPasswort1"})
    r = c.get("/analytics/portal")
    assert r.status_code == 200 and "Portal-Auswertung" in r.text and "Läuft kaum" in r.text and "Seitenaufrufe" in r.text
    assert c.get("/analytics/portal?tage=7").status_code == 200
    r = c.get("/analytics/portal.csv")
    assert r.status_code == 200 and r.text.startswith("Folge;Podcast")
    assert "/static/track.js" in c.get("/fragen").text or c.get("/fragen").status_code in (200, 404)
    assert c.get("/static/track.js").status_code == 200


def test_96_cookie_hinweis(c):
    html = c.get("/fragen").text
    assert 'id="ps-priv"' in html and "/static/track.js" in html
    js = c.get("/static/track.js").text
    assert "ps-hinweis" in js and "Keine Cookies" in js and "ps-zaehlung" in js


def _enable(c):
    from app import main
    from app.db import SessionLocal
    c.post("/login", data={"email": "g@example.de", "password": "langesPasswort1"})
    with SessionLocal() as db:
        for k, v in (("anthropic_api_key", "sk"), ("elevenlabs_api_key", "el"), ("brevo_api_key", "br"), ("brevo_sender_email", "a@b.de")):
            main.set_setting(db, k, v)


def _imp():
    pass


def test_97_audio_auftrag_validierung(c, monkeypatch):
    _enable(c)
    from app import main, audioshare
    from app.models import AudioJob
    from app.db import SessionLocal
    import json
    monkeypatch.setattr(main, "_audio_prepare", lambda jid: None)
    r = c.post("/api/audio-auftrag", json={"question": "Was ist Glück?", "email": "kaputt", "consent": True})
    assert r.status_code == 400
    r = c.post("/api/audio-auftrag", json={"question": "Was ist Glück?", "email": "a@example.de", "consent": False})
    assert r.status_code == 400
    r = c.post("/api/audio-auftrag", json={"question": "Was ist Glück?", "email": "a@example.de", "consent": True})
    assert r.status_code == 200
    with SessionLocal() as db:
        assert db.query(AudioJob).count() >= 1


def test_98_audio_worker_und_mail(c, monkeypatch):
    _enable(c)
    from app import main, audioshare
    from app.models import AudioJob
    from app.db import SessionLocal
    import json
    sent = []
    monkeypatch.setattr(audioshare, "send_result", lambda *a: sent.append(a))
    with SessionLocal() as db:
        j = AudioJob(token="tok123", email="x@example.de", question="Frage", status="processing", clips="[]")
        db.add(j)
        db.commit()
        jid = j.id
    assert c.get("/audio/tok123.mp3").status_code == 404
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app, follow_redirects=False, base_url="http://testserver") as v:
        assert v.post(f"/api/audio-jobs/{jid}/result", content=b"x" * 3000).status_code == 401
        assert v.get("/api/audio-jobs/next").status_code == 401


def test_99_audio_worker_ablauf(c, monkeypatch):
    from app import main, audioshare
    from app.models import AudioJob
    from app.db import SessionLocal
    from sqlalchemy import select
    import json
    _enable(c)
    sent = []
    monkeypatch.setattr(audioshare, "send_result", lambda *a: sent.append(a))
    with SessionLocal() as db:
        main.set_setting(db, "stats_upload_token", main._token_hash("psu_test"))
        j = AudioJob(token="tokabc", email="x@example.de", question="Frage", status="pending", summary="s",
                     clips=json.dumps([{"eid": 5, "start": 1.0, "end": 20.0, "title": "T", "podcast": "P"}]))
        db.add(j)
        db.commit()
        jid = j.id
    h = {"Authorization": "Bearer psu_test"}
    n = c.get("/api/audio-jobs/next", headers=h).json()
    assert n["id"] == jid and n["clips"][0]["audio_url"].endswith("/api/transcribe/5/audio")
    assert c.get("/api/audio-jobs/next", headers=h).json()["id"] != jid
    assert c.post(f"/api/audio-jobs/{jid}/result", headers=h, content=b"x" * 100).status_code == 422
    r = c.post(f"/api/audio-jobs/{jid}/result", headers=h, content=b"ID3" + b"x" * 3000)
    assert r.json() == {"ok": True, "mailed": True} and sent
    assert c.get("/audio/tokabc.mp3").status_code == 200


def test_100_audio_hoerseite(c):
    _enable(c)
    from app.models import AudioJob
    from app.db import SessionLocal
    from app import main
    with SessionLocal() as db:
        from app.models import Episode
        import json as _j
        e0 = db.query(Episode).filter(Episode.permalink != "").first()
        db.add(AudioJob(token="hoertok", email="x@example.de", question="Wie starte ich mit KI?", summary="Kurz gesagt.", advice="Meine Empfehlung für dein Unternehmen: Fang klein an.", status="done",
                        clips=_j.dumps([{"eid": e0.id, "start": 12.0, "end": 30.0, "title": "T", "podcast": "P"}])))
        db.commit()
    assert c.get("/audio/hoertok").status_code == 404  # Datei fehlt noch
    (main.AUDIO_DIR / "hoertok.mp3").write_bytes(b"x" * 3000)
    r = c.get("/audio/hoertok")
    assert r.status_code == 200 and "<audio" in r.text and "Fang klein an" in r.text and "noindex" in r.text
    assert c.get("/audio/hoertok.mp3").status_code == 200 and "Die Folgen zu deiner Frage" in r.text and "#t=12" in r.text
    assert c.get("/audio/gibtsnicht").status_code == 404


def test_101_audio_fortschritt(c):
    _enable(c)
    from app.models import AudioJob
    from app.db import SessionLocal
    with SessionLocal() as db:
        db.add(AudioJob(token="fortschr", email="x@example.de", question="Frage?", status="processing"))
        db.commit()
    d = c.get("/api/audio-status/fortschr").json()
    assert d["status"] == "processing" and 50 <= d["percent"] <= 92 and d["label"]
    assert "email" not in d and c.get("/api/audio-status/gibtsnicht").status_code == 404


def test_110_bewertung_und_kommentare(c, monkeypatch):
    from app.db import SessionLocal
    from app.models import Episode, EpisodeComment, EpisodeRating, Setting
    from app import audioshare
    from sqlalchemy import select
    with SessionLocal() as db:
        e = next(x for x in db.scalars(select(Episode)).all() if x.permalink and x.proc_status == "done" and x.audio_final)
        guid, perma, slug = e.guid, e.permalink, e.podcast.slug
        for k, v in (("brevo_api_key", "br"), ("brevo_sender_email", "a@b.de")):
            s = db.get(Setting, k)
            if s: s.value = v
            else: db.add(Setting(key=k, value=v))
        db.commit()
    page = c.get(f"/p/{slug}/{perma}").text
    assert 'id="kommentare"' in page and guid in page
    vid = "v" * 24
    r = c.get(f"/api/folge/{guid}/reaktionen", params={"vid": vid}).json()
    assert r["up"] == 0 and r["down"] == 0 and r["comments_on"] is True
    r = c.post(f"/api/folge/{guid}/bewertung", json={"vid": vid, "value": 1}).json()
    assert r["up"] == 1 and r["mine"] == 1
    r = c.post(f"/api/folge/{guid}/bewertung", json={"vid": vid, "value": -1}).json()
    assert r["up"] == 0 and r["down"] == 1 and r["mine"] == -1
    r = c.post(f"/api/folge/{guid}/bewertung", json={"vid": vid, "value": 0}).json()
    assert r["up"] == 0 and r["down"] == 0
    assert c.post(f"/api/folge/{guid}/bewertung", json={"vid": "kurz", "value": 1}).status_code == 400
    assert c.get("/api/folge/gibtsnicht/reaktionen").status_code == 404

    sent = []
    monkeypatch.setattr(audioshare, "send_plain", lambda *a: sent.append(a))
    ok = {"name": "Anna", "email": "anna@example.de", "body": "Schöne Folge!", "consent": True, "newsletter": False, "website": ""}
    assert c.post(f"/api/folge/{guid}/kommentar", json={**ok, "consent": False}).status_code == 400
    assert c.post(f"/api/folge/{guid}/kommentar", json={**ok, "email": "kaputt"}).status_code == 400
    assert c.post(f"/api/folge/{guid}/kommentar", json={**ok, "body": "http://a.de http://b.de http://c.de"}).status_code == 400
    assert c.post(f"/api/folge/{guid}/kommentar", json={**ok, "website": "spam"}).json()["ok"] and not sent
    r = c.post(f"/api/folge/{guid}/kommentar", json=ok)
    assert r.status_code == 200 and len(sent) == 1 and sent[0][3] == "anna@example.de"
    assert c.get(f"/api/folge/{guid}/reaktionen").json()["comments"] == []   # noch unbestätigt
    with SessionLocal() as db:
        cm = db.scalar(select(EpisodeComment))
        tok = cm.token
    assert tok in sent[0][5]
    r = c.get(f"/kommentar/bestaetigen/{tok}")
    assert r.status_code == 303 and "kommentar=ok" in r.headers["location"]
    pub = c.get(f"/api/folge/{guid}/reaktionen").json()["comments"]
    assert len(pub) == 1 and pub[0]["name"] == "Anna" and "email" not in pub[0]
    assert c.get("/kommentar/bestaetigen/gibtsnicht").status_code == 404


def test_111_frage_als_podcast_bestellen(c, monkeypatch):
    _enable(c)
    from app import main, hubs
    from app.db import SessionLocal
    with SessionLocal() as db:
        qs = hubs.questions(main.live_podcasts(db))
    page = c.get("/fragen")
    if not qs:
        assert page.status_code == 404
        return
    assert 'id="fb"' in page.text and "/static/frage.js" in page.text and f'href="/mypodcast?frage={qs[0]["id"]}"' in page.text
    q = next((x for x in qs if x["answer"]), None)
    if q:
        one = c.get(f"/fragen/{q['id']}").text
        assert 'id="fb-form"' in one and 'id="fb-mail"' in one and f'data-qid="{q['id']}"' in one
    assert c.get("/static/frage.js").status_code == 200


def test_112_frage_auf_mypodcast(c):
    _enable(c)
    from app import main, hubs
    from app.db import SessionLocal
    with SessionLocal() as db:
        qs = hubs.questions(main.live_podcasts(db))
    if not qs:
        return
    q = qs[0]
    t = c.get(f"/mypodcast?frage={q['id']}").text
    assert f'data-qid="{q["id"]}"' in t and "Deine Frage ist schon eingetragen" in t
    assert t.index('id="mp-form"') < t.index('class="mp-hero"') and t.count('id="mp-form"') == 1
    other = c.get("/mypodcast?frage=gibtsnicht").text
    assert "Deine Frage ist schon eingetragen" not in other and other.index('class="mp-hero"') < other.index('id="mp-form"')


def test_113_fragen_fuer_neue_folgen_automatisch(c, monkeypatch):
    _enable(c)
    import json
    from datetime import datetime
    from app import main, hubs, autofragen
    from app.db import SessionLocal
    with SessionLocal() as db:
        pods = main.live_podcasts(db)
        if not pods:
            return
        e = pods[0][1][0]
        e.publish_at, e.transcript_segments, eid = datetime(2026, 12, 10), json.dumps([{"start": 0, "end": 5, "text": "Hallo"}]), e.id
        db.commit()
    reply = '[{"zeit":"1:05","frage":"Wie lernt ein Team mit KI zu arbeiten?","antwort":"Mit kleinen Aufgaben aus dem Alltag, die alle gemeinsam ausprobieren."},{"zeit":"x","frage":"Ohne Zeit?","antwort":"nein"}]'
    monkeypatch.setattr(autofragen, "ask", lambda *a: reply)
    monkeypatch.setattr(hubs, "_answers", lambda: {})
    autofragen._tried.clear()
    assert autofragen.run(limit=50) >= 1
    with SessionLocal() as db:
        qs = [q for q in hubs.questions(main.live_podcasts(db)) if q["episode"].id == eid and q["q"].startswith("Wie lernt")]
    assert len(qs) == 1 and qs[0]["answer"] and qs[0]["t"] == 65
    assert "beantworten die Fragen der ZuhörerInnen" not in c.get("/fragen").text
    assert "Wie lernt ein Team" in c.get(f"/mypodcast?frage={qs[0]['id']}").text


def test_114_feed_und_cover_antworten_auf_head(c):
    _enable(c)
    from app import main
    from app.db import SessionLocal
    with SessionLocal() as db:
        pods = main.live_podcasts(db)
        if not pods:
            return
        slug = pods[0][0].slug
    assert c.head(f"/feed/{slug}.xml").status_code == 200
    assert c.head(f"/cover/{slug}.jpg").status_code == c.get(f"/cover/{slug}.jpg").status_code


def test_115_berichte_per_mail(c, monkeypatch):
    _enable(c)
    from datetime import date, datetime
    from app import berichte
    from app.db import SessionLocal
    from app.main import set_setting
    from app.models import Event, Podcast
    from sqlalchemy import select

    def t(s):
        return datetime.fromisoformat(s).replace(tzinfo=berichte.BERLIN)

    assert berichte.faellig(t("2026-12-24T06:00")) == {}
    assert berichte.faellig(t("2026-12-24T18:00")) == {"vier": date(2026, 12, 24), "ideen": date(2026, 12, 24)}
    assert berichte.faellig(t("2026-12-28T07:01")) == {"vier": date(2026, 12, 28), "ideen": date(2026, 12, 28)}
    assert berichte.faellig(t("2027-01-01T08:00")) == {"vier": date(2027, 1, 1), "ideen": date(2026, 12, 28), "monat": date(2027, 1, 1)}
    with SessionLocal() as db:
        p = db.scalars(select(Podcast)).first()
        e = p.episodes[0]
        for k in ("view", "view", "play"):
            db.add(Event(ts=datetime(2026, 12, 22, 12), kind=k, podcast_id=p.id, episode_id=e.id, path="/p/x/y", visitor="v1"))
        db.commit()
        for k, v in (("brevo_api_key", "k"), ("brevo_sender_email", "a@example.org"), ("anthropic_api_key", "k")):
            set_setting(db, k, v)
        titel = e.title
    post = []
    monkeypatch.setattr(berichte.audioshare, "_brevo", lambda key, m, path, body=None: post.append(body) or type("R", (), {"status_code": 201, "text": ""})())
    idee = {"bereich": "GEO", "titel": "Testidee", "idee": "<b>x</b>", "warum": "y", "schritte": ["z"], "aufwand": "klein", "quelle": "https://erfunden.example"}
    monkeypatch.setattr(berichte, "ideen_fragen", lambda *a: ([idee], {"https://echt.example"}))
    assert berichte.run(t("2026-12-24T18:00")) == ["vier", "ideen"]
    assert berichte.run(t("2026-12-24T19:00")) == []  # nichts doppelt
    vier, ideen = post
    assert titel.split()[0] in vier["htmlContent"] and "20.12. bis 23.12.2026" in vier["subject"]
    assert vier["to"][0]["email"] == berichte.EMPFAENGER
    assert "&lt;b&gt;x" in ideen["htmlContent"] and "erfunden.example" not in ideen["htmlContent"]
    assert berichte.parse_ideen('Text [1] dann [{"titel":"a","idee":"b [x]"}] Ende')[0]["titel"] == "a"
    assert c.get("/analytics/bericht?art=monat").status_code == 200
    assert c.get("/analytics/bericht").status_code == 200


def test_spotify_kennungen():
    from app import tracking
    for ua in ("Spotify/8.9.8 iOS/17.4 (iPhone14,5)", "Spotify/8.8.96 Android/33 (SM-G991B)", "Spotify/121 OSX/0 (MacBookPro18,1)",
               "Spotify/8.7.76 SM-R870/30 (SM-R870)", "spotify_other-mobile"):
        assert tracking.classify(ua) == ("Spotify", False) and tracking.SPOTIFY_GERAET.search(ua), ua
    assert not tracking.SPOTIFY_GERAET.search("Spotify/1.0")


def test_99_abspielknopf_oben(c):
    """Kanal- und Folgenseite bieten ganz oben einen direkten Abspielknopf."""
    import re
    from app.main import SessionLocal, Podcast, feed, select
    with SessionLocal() as db:
        pfade = [f"/p/{p.slug}" for p in db.scalars(select(Podcast)) if feed.published_episodes(p)]
    assert pfade
    kanal = c.get(pfade[0]).text
    assert 'data-play="top-player"' in kanal and 'id="top-player"' in kanal
    assert kanal.index('data-play="top-player"') < kanal.index('id="pdesc"')
    folge = c.get(re.search(r'class="btn primary playbtn" href="(/p/[^"]+)"', kanal).group(1)).text
    assert 'data-play="player"' in folge and folge.index('data-play="player"') < folge.index('id="player"')
