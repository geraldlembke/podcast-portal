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


def _add_missing_columns():
    """create_all legt nur neue Tabellen an. Spalten, die später dazukamen, werden hier nachgetragen."""
    insp = inspect(engine)
    if not insp.has_table("downloads"):
        return
    have = {c["name"] for c in insp.get_columns("downloads")}
    add = {"bytes_sent": "INTEGER DEFAULT 0", "reason": "VARCHAR(20) DEFAULT ''"}
    with engine.begin() as con:
        for name, ddl in add.items():
            if name not in have:
                con.execute(text(f"ALTER TABLE downloads ADD COLUMN {name} {ddl}"))
