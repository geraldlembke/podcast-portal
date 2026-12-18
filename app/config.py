import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data")).resolve()
DATABASE_URL = os.environ.get("DATABASE_URL", f"sqlite:///{DATA_DIR}/portal.db")
SECRET_KEY = os.environ.get("SECRET_KEY", "")
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
TIMEZONE = "Europe/Berlin"
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "500"))

for sub in ("audio/orig", "audio/final", "audio/parts", "assets", "covers"):
    (DATA_DIR / sub).mkdir(parents=True, exist_ok=True)


def secret() -> str:
    """Geheimer Schlüssel. Ohne Umgebungsvariable wird einmalig einer im Datenordner angelegt."""
    if SECRET_KEY:
        return SECRET_KEY
    f = DATA_DIR / ".secret"
    if not f.exists():
        import secrets
        f.write_text(secrets.token_hex(32))
        f.chmod(0o600)
    return f.read_text().strip()
