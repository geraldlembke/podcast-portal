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
    _refresh_legal_copy()


def _add_missing_columns():
    """create_all legt nur neue Tabellen an. Spalten, die später dazukamen, werden hier nachgetragen."""
    insp = inspect(engine)
    wanted = {"downloads": {"bytes_sent": "INTEGER DEFAULT 0", "reason": "VARCHAR(20) DEFAULT ''"},
              "audio_jobs": {"advice": "TEXT DEFAULT ''", "sections": "TEXT DEFAULT ''"},
              "episodes": {"source_guid": "VARCHAR(500) DEFAULT ''", "auto_ad": "INTEGER DEFAULT 0"},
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
