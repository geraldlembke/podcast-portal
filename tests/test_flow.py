import json, re, subprocess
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
    assert c.get("/").status_code == 303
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

    # Zählregeln
    def hit(ua, rng=None, ip="1.2.3.4", method="get"):
        h = {"user-agent": ua, "x-forwarded-for": ip}
        if rng:
            h["range"] = rng
        return getattr(c, method)(url, headers=h)

    assert hit(APPLE).status_code == 200
    hit(APPLE)                       # gleiches Gerät, gleicher Tag: zählt nicht doppelt
    hit(APPLE, ip="9.9.9.9")         # anderes Gerät: zählt
    hit("curl/8.4", ip="5.5.5.5")    # Bot: zählt nicht
    hit("Spotify/8.9 Android", ip="6.6.6.6")  # Spotify-Abruf: zählt nicht (Import)
    hit("Overcast/3.0", rng="bytes=5000-", ip="7.7.7.7")  # mitten drin gestartet: zählt nicht
    r = hit("Overcast/3.0", rng="bytes=0-", ip="7.7.7.7")  # von vorn: zählt
    assert r.status_code in (200, 206)
    hit(APPLE, ip="8.8.8.8", method="head")  # HEAD zählt nicht
    from app.db import SessionLocal
    from app.models import Download
    from sqlalchemy import select, func
    with SessionLocal() as db:
        counted = db.scalar(select(func.count()).select_from(Download).where(Download.counted.is_(True), Download.kind == "audio"))
        assert counted == 3, counted
        assert db.scalar(select(func.count()).select_from(Download).where(Download.is_bot.is_(True))) >= 1
        # Keine IP im Protokoll
        rows = db.scalars(select(Download)).all()
        assert not any("1.2.3.4" in (d.visitor + d.user_agent) for d in rows)
    # Verwaltungsseiten
    assert c.get("/episodes/1/analytics").status_code == 200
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
    assert s["own_total"] == 3
    assert s["external_total"] == 42            # nur Spotify wird addiert
    assert s["total"] == 45
    assert dict(s["compare"]) == {"apple": 40}  # Apple nur zum Abgleich
    bad = c.post("/episodes/1/stats/import", data={"source": "spotify"}, files={"file": ("x.csv", b"foo,bar\n1,2\n", "text/csv")})
    assert "err=" in bad.headers["location"]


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
