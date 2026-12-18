import bcrypt
from fastapi import Request, HTTPException
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from . import config

COOKIE = "portal_session"
MAX_AGE = 60 * 60 * 24 * 14


def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode()[:72], bcrypt.gensalt()).decode()


def check_password(pw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(pw.encode()[:72], hashed.encode())
    except ValueError:
        return False


def _ser() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(config.secret(), salt="session")


def make_cookie(user_id: int) -> str:
    return _ser().dumps({"u": user_id})


def read_cookie(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return _ser().loads(value, max_age=MAX_AGE)["u"]
    except (BadSignature, SignatureExpired, KeyError):
        return None


class NeedLogin(Exception):
    pass


def csrf_ok(request: Request) -> bool:
    """Schreibende Anfragen müssen von unserer eigenen Seite kommen."""
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return True
    from urllib.parse import urlparse
    return urlparse(origin).netloc == request.headers.get("host")
