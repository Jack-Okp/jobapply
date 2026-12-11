"""Single-user password login for hosted deployments.

Design: one shared password (APP_PASSWORD). A correct password sets an HttpOnly, SameSite=Lax cookie holding an
expiry time and an HMAC-SHA256 signature made with a server-side secret. No password is ever stored in the cookie.
Failed logins are rate-limited per client IP.
"""
import functools
import hashlib
import hmac
import threading
import time

from . import config

COOKIE = "ja_session"
OPEN_PATHS = {"/login", "/api/login", "/api/me", "/healthz", "/favicon.ico"}


@functools.lru_cache(maxsize=1)
def _secret() -> bytes:
    return config.session_secret()


def _sign(msg: str) -> str:
    return hmac.new(_secret(), msg.encode(), hashlib.sha256).hexdigest()


def make_token(now: float | None = None) -> str:
    exp = int((now or time.time()) + config.SESSION_DAYS * 86400)
    body = f"v1.{exp}"
    return f"{body}.{_sign(body)}"


def valid_token(token: str | None, now: float | None = None) -> bool:
    if not token:
        return False
    try:
        version, exp, sig = token.split(".")
        if version != "v1" or not hmac.compare_digest(sig, _sign(f"{version}.{exp}")):
            return False
        return int(exp) > (now or time.time())
    except (ValueError, TypeError):
        return False


def check_password(candidate: str) -> bool:
    if not config.APP_PASSWORD:
        return True
    a = hashlib.sha256((candidate or "").encode()).digest()
    b = hashlib.sha256(config.APP_PASSWORD.encode()).digest()
    return hmac.compare_digest(a, b)


class RateLimiter:
    """Allows `limit` failures per `window` seconds per key; then answers with how long to wait."""

    def __init__(self, limit: int = 5, window: int = 600):
        self.limit, self.window = limit, window
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def wait_seconds(self, key: str, now: float | None = None) -> int:
        now = now or time.time()
        with self._lock:
            fails = [t for t in self._fails.get(key, []) if now - t < self.window]
            self._fails[key] = fails
            if len(fails) >= self.limit:
                return int(self.window - (now - fails[0])) + 1
        return 0

    def fail(self, key: str, now: float | None = None):
        with self._lock:
            self._fails.setdefault(key, []).append(now or time.time())

    def reset(self, key: str):
        with self._lock:
            self._fails.pop(key, None)


limiter = RateLimiter()
