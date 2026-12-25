import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import ForeignKey, String, Text, Integer, Float, Boolean, DateTime, Date, UniqueConstraint, Index
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def now() -> datetime:
    """UTC ohne Zeitzone gespeichert; Anzeige rechnet nach Berlin um."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_guid() -> str:
    return str(uuid.uuid4())


class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    created: Mapped[datetime] = mapped_column(DateTime, default=now)
    podcasts: Mapped[list["Podcast"]] = relationship(back_populates="org")


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(200), unique=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    password_hash: Mapped[str] = mapped_column(String(200))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    created: Mapped[datetime] = mapped_column(DateTime, default=now)


class Membership(Base):
    """Wer gehört zu welcher Organisation, mit welcher Rolle (owner, editor, viewer)."""
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("user_id", "org_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(20), default="editor")
    user: Mapped[User] = relationship()
    org: Mapped[Organization] = relationship()


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Podcast(Base):
    __tablename__ = "podcasts"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    guid: Mapped[str] = mapped_column(String(40), default=new_guid, unique=True)
    # Allgemein
    title: Mapped[str] = mapped_column(String(300))
    subtitle: Mapped[str] = mapped_column(String(300), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    author: Mapped[str] = mapped_column(String(200), default="")
    owner_email: Mapped[str] = mapped_column(String(200), default="")
    language: Mapped[str] = mapped_column(String(10), default="de")
    category: Mapped[str] = mapped_column(String(100), default="Society & Culture")
    podcast_type: Mapped[str] = mapped_column(String(20), default="episodic")  # episodic | serial
    explicit: Mapped[bool] = mapped_column(Boolean, default=False)
    website: Mapped[str] = mapped_column(String(300), default="")
    apple_url: Mapped[str] = mapped_column(String(500), default="")
    spotify_url: Mapped[str] = mapped_column(String(500), default="")
    deezer_url: Mapped[str] = mapped_column(String(500), default="")
    amazon_url: Mapped[str] = mapped_column(String(500), default="")
    copyright: Mapped[str] = mapped_column(String(300), default="")
    cover_path: Mapped[str] = mapped_column(String(300), default="")
    keywords: Mapped[str] = mapped_column(Text, default="")
    # Audio
    normalize: Mapped[bool] = mapped_column(Boolean, default=True)
    target_lufs: Mapped[float] = mapped_column(Float, default=-16.0)
    bitrate_kbps: Mapped[int] = mapped_column(Integer, default=128)
    # Intro & Outro
    intro_asset_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    outro_asset_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Werbung automatisch nach dem Jingle (0 = aus)
    auto_ad_asset_id: Mapped[int] = mapped_column(Integer, default=0)
    auto_ad_jingle_id: Mapped[int] = mapped_column(Integer, default=0)
    # Feed
    feed_title_prefix: Mapped[str] = mapped_column(String(100), default="")
    # KI-Texte: Schreibstil und Hinweise für diesen Podcast
    ai_style: Mapped[str] = mapped_column(Text, default="")
    created: Mapped[datetime] = mapped_column(DateTime, default=now)

    org: Mapped[Organization] = relationship(back_populates="podcasts")
    episodes: Mapped[list["Episode"]] = relationship(back_populates="podcast", cascade="all, delete-orphan",
                                                     order_by="Episode.number.desc()")
    assets: Mapped[list["Asset"]] = relationship(back_populates="podcast", cascade="all, delete-orphan")


class Asset(Base):
    """Audiodateien des Podcasts: Intro, Outro und Werbespots."""
    __tablename__ = "assets"
    id: Mapped[int] = mapped_column(primary_key=True)
    podcast_id: Mapped[int] = mapped_column(ForeignKey("podcasts.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(20))  # intro | outro | ad
    name: Mapped[str] = mapped_column(String(200))
    path: Mapped[str] = mapped_column(String(300))
    duration: Mapped[float] = mapped_column(Float, default=0)
    created: Mapped[datetime] = mapped_column(DateTime, default=now)
    podcast: Mapped[Podcast] = relationship(back_populates="assets")


class Episode(Base):
    __tablename__ = "episodes"
    __table_args__ = (UniqueConstraint("podcast_id", "permalink"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    podcast_id: Mapped[int] = mapped_column(ForeignKey("podcasts.id", ondelete="CASCADE"))
    guid: Mapped[str] = mapped_column(String(40), default=new_guid, unique=True)  # bleibt für immer gleich
    # Originale Kennung aus dem alten Feed, wenn sie zu lang für Dateinamen war. Der Feed nennt sie unverändert.
    source_guid: Mapped[str] = mapped_column(String(500), default="")
    # Allgemein
    title: Mapped[str] = mapped_column(String(300))
    subtitle: Mapped[str] = mapped_column(String(500), default="")
    description: Mapped[str] = mapped_column(Text, default="")   # Beschreibung (Klartext)
    summary: Mapped[str] = mapped_column(Text, default="")       # Shownotes kurz
    shownotes: Mapped[str] = mapped_column(Text, default="")     # Shownotes lang
    episode_type: Mapped[str] = mapped_column(String(20), default="full")  # full | trailer | bonus
    number: Mapped[int] = mapped_column(Integer, default=1)
    season: Mapped[int | None] = mapped_column(Integer, nullable=True)
    permalink: Mapped[str] = mapped_column(String(200))
    cover_path: Mapped[str] = mapped_column(String(300), default="")
    tags: Mapped[str] = mapped_column(Text, default="")
    authors: Mapped[str] = mapped_column(String(300), default="")
    explicit: Mapped[bool] = mapped_column(Boolean, default=False)
    # Status
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | scheduled | published
    publish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created: Mapped[datetime] = mapped_column(DateTime, default=now)
    # Medien
    audio_orig: Mapped[str] = mapped_column(String(300), default="")
    trim_end: Mapped[float] = mapped_column(Float, default=0)  # Sekunden am Ende der Originalaufnahme, die wegfallen (altes Outro)
    trim_start: Mapped[float] = mapped_column(Float, default=0)  # Sekunden am Anfang der Originalaufnahme, die weggeschnitten werden (altes Intro)
    audio_final: Mapped[str] = mapped_column(String(300), default="")
    duration: Mapped[float] = mapped_column(Float, default=0)
    final_bytes: Mapped[int] = mapped_column(Integer, default=0)
    proc_status: Mapped[str] = mapped_column(String(20), default="none")  # none | processing | done | error
    proc_message: Mapped[str] = mapped_column(Text, default="")
    auto_ad: Mapped[int] = mapped_column(Integer, default=0)  # eingebauter Spot; negativ: Jingle nicht erkannt oder Fehler
    timeline: Mapped[str] = mapped_column(Text, default="[]")  # JSON [{orig, final}] für die Umrechnung der Kapitelzeiten
    # Transkript, Kapitel, Social, SEO
    transcript_segments: Mapped[str] = mapped_column(Text, default="[]")  # JSON [{start,end,text}]
    transcript_status: Mapped[str] = mapped_column(String(20), default="none")  # none | processing | done | error
    chapters: Mapped[str] = mapped_column(Text, default="[]")  # JSON [{start,title}] bezogen auf die Originalaufnahme
    social_text: Mapped[str] = mapped_column(Text, default="")
    seo_title: Mapped[str] = mapped_column(String(300), default="")
    seo_description: Mapped[str] = mapped_column(String(500), default="")
    kurzfrage: Mapped[str] = mapped_column(String(200), default="")  # Frage zur Kurzantwort
    kurzantwort: Mapped[str] = mapped_column(Text, default="")  # „Kurz gesagt“: drei Sätze ganz oben auf der Folgenseite
    kurz_stand: Mapped[str] = mapped_column(String(10), default="")  # Tag der letzten Änderung, JJJJ-MM-TT

    podcast: Mapped[Podcast] = relationship(back_populates="episodes")
    insertions: Mapped[list["AdInsertion"]] = relationship(back_populates="episode", cascade="all, delete-orphan",
                                                           order_by="AdInsertion.position_order")

    @property
    def segments(self) -> list[dict]:
        return json.loads(self.transcript_segments or "[]")

    @property
    def chapter_list(self) -> list[dict]:
        return json.loads(self.chapters or "[]")

    def to_final(self, t: float) -> float:
        """Rechnet eine Zeit der Originalaufnahme in die Zeit der fertigen Datei um (Intro und Spots verschieben alles)."""
        best = None
        for part in json.loads(self.timeline or "[]"):
            if part.get("orig") is not None and part["orig"] <= t + 1e-6:
                best = part
        return best["final"] + (t - best["orig"]) if best else t

    @property
    def final_chapters(self) -> list[dict]:
        out = [{"start": round(self.to_final(float(c.get("start", 0))), 3), "title": c.get("title", "")} for c in self.chapter_list]
        return sorted(out, key=lambda c: c["start"])

    @property
    def final_segments(self) -> list[dict]:
        return [{**x, "start": self.to_final(x["start"]), "end": self.to_final(x["end"])} for x in self.segments]

    @property
    def transcript_text(self) -> str:
        return "\n".join(s["text"].strip() for s in self.segments)


class AdInsertion(Base):
    """Ein Werbespot in einer Folge: vorn (pre), in der Mitte (mid) bei Sekunde X oder hinten (post)."""
    __tablename__ = "ad_insertions"
    id: Mapped[int] = mapped_column(primary_key=True)
    episode_id: Mapped[int] = mapped_column(ForeignKey("episodes.id", ondelete="CASCADE"))
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    position: Mapped[str] = mapped_column(String(10))  # pre | mid | post
    at_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)  # nur bei mid
    position_order: Mapped[int] = mapped_column(Integer, default=0)
    episode: Mapped[Episode] = relationship(back_populates="insertions")
    asset: Mapped[Asset] = relationship()


class Download(Base):
    """Ein Abruf über unseren Server (Audio oder Feed). Die IP wird nie gespeichert, nur ein Tages-Hash."""
    __tablename__ = "downloads"
    __table_args__ = (Index("ix_dl_ep_ts", "episode_id", "ts"), Index("ix_dl_pod_ts", "podcast_id", "ts"))
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=now)
    podcast_id: Mapped[int] = mapped_column(Integer)
    episode_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(10))  # audio | feed
    visitor: Mapped[str] = mapped_column(String(40))  # Tages-Hash aus IP + Gerätekennung
    user_agent: Mapped[str] = mapped_column(String(300), default="")
    app: Mapped[str] = mapped_column(String(60), default="Unbekannt")
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False)
    range_start: Mapped[int] = mapped_column(Integer, default=0)
    counted: Mapped[bool] = mapped_column(Boolean, default=False)  # zählt als Hörer-Abruf
    bytes_sent: Mapped[int] = mapped_column(Integer, default=0)  # tatsächlich ausgelieferte Bytes dieses Abrufs
    reason: Mapped[str] = mapped_column(String(20), default="")  # gezaehlt | bot | spotify | kurz | doppelt | offen


class ExternalStat(Base):
    """Zahlen aus Spotify, Apple & Co., die dort entstehen und bei uns nicht im Protokoll auftauchen."""
    __tablename__ = "external_stats"
    __table_args__ = (UniqueConstraint("episode_id", "source", "day"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    episode_id: Mapped[int] = mapped_column(ForeignKey("episodes.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(30))  # spotify | apple | amazon | other
    day: Mapped[datetime] = mapped_column(Date)
    plays: Mapped[int] = mapped_column(Integer, default=0)


class Event(Base):
    """Ein Ereignis auf der öffentlichen Website (Seitenaufruf, Wiedergabe, Klick, Crawler-Besuch).
    Es gibt weder Cookies noch IP-Adressen: nur ein Tages-Kürzel, das sich am nächsten Tag ändert."""
    __tablename__ = "events"
    __table_args__ = (Index("ix_ev_kind_ts", "kind", "ts"), Index("ix_ev_ep_ts", "episode_id", "ts"),
                      Index("ix_ev_path_ts", "path", "ts"))
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=now)
    kind: Mapped[str] = mapped_column(String(12))  # view | leave | play | listen | progress | click | bot
    path: Mapped[str] = mapped_column(String(200), default="")
    podcast_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    episode_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    visitor: Mapped[str] = mapped_column(String(40), default="")
    label: Mapped[str] = mapped_column(String(120), default="")
    value: Mapped[int] = mapped_column(Integer, default=0)
    value2: Mapped[int] = mapped_column(Integer, default=0)
    ref_kind: Mapped[str] = mapped_column(String(12), default="")  # direkt | suche | ki | social | kampagne | sonstige | intern
    ref_host: Mapped[str] = mapped_column(String(80), default="")
    device: Mapped[str] = mapped_column(String(10), default="")
    browser: Mapped[str] = mapped_column(String(20), default="")


class AudioJob(Base):
    """Auftrag für eine Audio-Zusammenfassung zu einer Frage: gesprochener Text plus Originalausschnitte aus den Folgen."""
    __tablename__ = "audio_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(60), unique=True)
    email: Mapped[str] = mapped_column(String(200), default="")
    question: Mapped[str] = mapped_column(String(600), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    advice: Mapped[str] = mapped_column(Text, default="")
    clips: Mapped[str] = mapped_column(Text, default="[]")
    sections: Mapped[str] = mapped_column(Text, default="")  # JSON {sections:[{id,label,start}], total}; vom Mac beim Hochladen gesetzt
    status: Mapped[str] = mapped_column(String(20), default="planning")  # planning, pending, processing, done, failed, expired
    newsletter: Mapped[bool] = mapped_column(Boolean, default=False)
    visitor: Mapped[str] = mapped_column(String(64), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    mail_error: Mapped[str] = mapped_column(Text, default="")
    created: Mapped[datetime] = mapped_column(DateTime, default=now)
    claimed: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    done_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    mailed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class EpisodeRating(Base):
    """Daumen hoch (1) oder runter (-1) zu einer Folge. Die Kennung stammt aus dem Browser (Zufallswert), nicht aus Personendaten."""
    __tablename__ = "episode_ratings"
    __table_args__ = (UniqueConstraint("episode_id", "vid"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    episode_id: Mapped[int] = mapped_column(ForeignKey("episodes.id", ondelete="CASCADE"), index=True)
    vid: Mapped[str] = mapped_column(String(40))
    value: Mapped[int] = mapped_column(Integer, default=0)
    created: Mapped[datetime] = mapped_column(DateTime, default=now)


class EpisodeComment(Base):
    """Kommentar unter einer Folge. Sichtbar wird er erst, wenn die Adresse per Link bestätigt wurde."""
    __tablename__ = "episode_comments"
    id: Mapped[int] = mapped_column(primary_key=True)
    episode_id: Mapped[int] = mapped_column(ForeignKey("episodes.id", ondelete="CASCADE"), index=True)
    token: Mapped[str] = mapped_column(String(60), unique=True)
    name: Mapped[str] = mapped_column(String(80), default="")
    email: Mapped[str] = mapped_column(String(200), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="unconfirmed")  # unconfirmed, published, hidden
    newsletter: Mapped[bool] = mapped_column(Boolean, default=False)
    reply: Mapped[str] = mapped_column(Text, default="")
    reply_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    visitor: Mapped[str] = mapped_column(String(64), default="")
    created: Mapped[datetime] = mapped_column(DateTime, default=now)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    episode: Mapped["Episode"] = relationship()
