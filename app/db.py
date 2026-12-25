from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker, DeclarativeBase

from .config import DATABASE_URL


class Base(DeclarativeBase):
    pass


_kw = {"connect_args": {"check_same_thread": False}} if DATABASE_URL.startswith("sqlite") else {"pool_pre_ping": True}
engine = create_engine(DATABASE_URL, **_kw)

if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _fk(dbapi_con, _):
        dbapi_con.execute("PRAGMA foreign_keys=ON")

SessionLocal = sessionmaker(engine, expire_on_commit=False)


def init_db():
    from . import models  # noqa: F401
    Base.metadata.create_all(engine)
    _add_missing_columns()
    _seed_test_sections()
    _seed_profcast_trim()
    _seed_trim_end()
    _rename_neue_episode()
    _seed_kurzantworten()
    _refresh_legal_copy()


def _rename_neue_episode():
    """Adressen wie „198-neue-episode“ bekommen den Titel. Die alte Adresse wird gemerkt und leitet weiter."""
    import re
    from .models import Episode, Setting
    with SessionLocal() as db:
        from .main import slugify
        for e in db.query(Episode).filter(Episode.permalink.like("%new%episode%") | Episode.permalink.like("%neue-episode%")).all():
            m = re.fullmatch(r"(\d+-)?(neue|new)-episode(-\d+)?", e.permalink)
            titel = slugify(e.title or "")
            if not m or titel in ("folge", "neue-episode", "new-episode"):
                continue
            neu = ((m.group(1) or "") + titel)[:80].strip("-")
            if db.query(Episode).filter(Episode.podcast_id == e.podcast_id, Episode.permalink == neu).first():
                continue
            db.merge(Setting(key=f"alt:{e.podcast_id}:{e.permalink}"[:100], value=str(e.id)))
            e.permalink = neu
        db.commit()


def _seed_kurzantworten():
    """Einmalig je Folge: Frage und Antwort für „Kurz gefragt“. Im Portal geänderte oder geleerte Texte bleiben."""
    import json
    from pathlib import Path
    from .models import Episode, Podcast, Setting
    data = json.loads((Path(__file__).parent / "kurzantworten.json").read_text(encoding="utf-8"))
    with SessionLocal() as db:
        for key, t in data.items():
            slug, perma = key.split("/", 1)
            e = db.query(Episode).join(Podcast).filter(Podcast.slug == slug, Episode.permalink == perma).first()
            if not e or db.get(Setting, f"kurz_v3:{e.id}"):
                continue
            stand_v2 = db.get(Setting, f"kurz_v2:{e.id}")
            neu_hier = not stand_v2 and not db.get(Setting, f"kurz_seed:{e.id}") and not e.kurzantwort
            unveraendert = e.kurzantwort == t.get("vorher") if not stand_v2 else (
                "davor" in t and e.kurzantwort == t["davor"] and e.kurzfrage == t["davor_frage"])
            if neu_hier or unveraendert:
                e.kurzfrage, e.kurzantwort, e.kurz_stand = t["frage"], t["antwort"], "2026-12-25"
            for k in ("kurz_v2", "kurz_v3"):
                if not db.get(Setting, f"{k}:{e.id}"):
                    db.add(Setting(key=f"{k}:{e.id}", value="1"))
        db.commit()


def _add_missing_columns():
    """create_all legt nur neue Tabellen an. Spalten, die später dazukamen, werden hier nachgetragen."""
    insp = inspect(engine)
    wanted = {"downloads": {"bytes_sent": "INTEGER DEFAULT 0", "reason": "VARCHAR(20) DEFAULT ''"},
              "audio_jobs": {"advice": "TEXT DEFAULT ''", "sections": "TEXT DEFAULT ''"},
              "episodes": {"source_guid": "VARCHAR(500) DEFAULT ''", "auto_ad": "INTEGER DEFAULT 0", "trim_start": "FLOAT DEFAULT 0", "trim_end": "FLOAT DEFAULT 0",
                           "kurzfrage": "VARCHAR(200) DEFAULT ''", "kurzantwort": "TEXT DEFAULT ''", "kurz_stand": "VARCHAR(10) DEFAULT ''"},
              "podcasts": {**{c: "VARCHAR(500) DEFAULT ''" for c in ("apple_url", "spotify_url", "deezer_url", "amazon_url")},
                           "auto_ad_asset_id": "INTEGER DEFAULT 0", "auto_ad_jingle_id": "INTEGER DEFAULT 0"}}
    for table, add in wanted.items():
        if not insp.has_table(table):
            continue
        have = {c["name"] for c in insp.get_columns(table)}
        with engine.begin() as con:
            for name, ddl in add.items():
                if name not in have:
                    con.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


def _refresh_legal_copy():
    """Liegt in den Einstellungen noch eine unveränderte Kopie des alten Standardtextes, gilt wieder der aktuelle Standard."""
    from .models import Setting
    from .legal_alt import DATENSCHUTZ_ALT
    norm = lambda s: "\n".join(x.rstrip() for x in s.replace("\r\n", "\n").strip().split("\n"))
    with SessionLocal() as db:
        s = db.get(Setting, "datenschutz")
        if s and norm(s.value) == norm(DATENSCHUTZ_ALT):
            db.delete(s)
            db.commit()
        # Steinbeis ist nicht mehr Anbieter: Impressum und Verantwortlicher lauten auf die Privatperson.
        imp = db.get(Setting, "impressum")
        if imp and "Steinbeis" in imp.value:
            db.delete(imp)
        ds = db.get(Setting, "datenschutz")
        if ds and "Steinbeis" in ds.value:
            ds.value = ds.value.replace(
                "Steinbeis Transferzentrum Digitale Medien und Kommunikation, Leitung Prof. Dr. Gerald Lembke, Johannisbeerweg 13, 69469 Weinheim, E-Mail: Gerald.Lembke@learnact.eu. Rechtsträger ist die Steinbeis GmbH & Co. KG für Technologietransfer, Adornostraße 8, 70599 Stuttgart.",
                "Prof. Dr. Gerald Lembke, Johannisbeerweg 13, 69469 Weinheim, E-Mail: Gerald.Lembke@learnact.eu.")
        db.commit()


def _seed_test_sections():
    """Einmalig: Abschnittszeiten der ersten Testseite (aus der fertigen MP3 gemessen). Greift nur, solange dort noch nichts steht."""
    import json
    from .models import AudioJob
    tok = "jxB1-dhRqS5GNMOs9yNBYKKYhC4kx51p"
    secs = [("summary", "Summary", 0), ("ad", "Werbung", 81.9), ("clip1", "Zitat", 125.4), ("clip2", "Zitat", 162.1), ("clip3", "Zitat", 232.5), ("advice", "Tipp", 288.8)]
    with engine.begin() as con:
        con.execute(text("UPDATE audio_jobs SET sections=:s WHERE token=:t AND (sections IS NULL OR sections='')"),
                    {"s": json.dumps({"sections": [{"id": a, "label": b, "start": c} for a, b, c in secs], "total": 330.3}), "t": tok})


def _seed_profcast_trim():
    """Einmalig: PROFCAST-Folgen, bei denen das alte Intro sicher erkannt wurde (rund 50 s). Es wird beim Neuberechnen weggeschnitten."""
    cuts = {"a05595b6bfc49e3fed62c8f041211d9ef6aa87ae": 51.26, "b5cf1b91b7eed739a43e0c0144c5d4d6": 51.26,
            "c584912dd7baf5e1720180b19d1e27f0a8319e78": 50.52, "99bc10c6fdb6663803517001c8e1785b5401b5e3": 50.04,
            "b45c227aa5f4441e6d5fbfac39282e1ca03a1e63": 50.06, "1098a2c7fbde44c86f0ec4575e185e59": 50.60,
            "92a83ad8cb849b9c6acc4b44a6bc38c1": 28.24, "974fa2c0037ee9cbeff5b07956640c86": 28.24,
            "415534bfdacc9199ebb44b14cc93214c": 28.30}
    with engine.begin() as con:
        for g, t in cuts.items():
            con.execute(text("UPDATE episodes SET trim_start=:t WHERE (guid=:g OR source_guid=:g) AND (trim_start IS NULL OR trim_start=0)"), {"t": t, "g": g})
        # Zweite Runde, nach Prüfung der Originalaufnahmen (Folgen 87 und 94, altes Intro rund 50 s)
        for i, t in {87: 50.16, 94: 52.10}.items():
            con.execute(text("UPDATE episodes SET trim_start=:t WHERE id=:i AND (trim_start IS NULL OR trim_start=0)"), {"t": t, "i": i})


def _seed_trim_end():
    """Einmalig: Das alte Outro (rund 20 s) und überlange Schlusspausen werden beim Neuberechnen am Ende weggeschnitten."""
    from .trim_end_data import TRIM_END
    with engine.begin() as con:
        for g, t in TRIM_END.items():
            con.execute(text("UPDATE episodes SET trim_end=:t WHERE (guid=:g OR source_guid=:g) AND (trim_end IS NULL OR trim_end=0)"), {"t": t, "g": g})
