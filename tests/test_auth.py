import pytest
from fastapi.testclient import TestClient

from app import auth, config, db
from app.main import app


@pytest.fixture()
def hosted(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "APP_PASSWORD", "correct horse battery")
    monkeypatch.setattr(auth, "limiter", auth.RateLimiter(limit=5, window=600))
    with TestClient(app, follow_redirects=False) as c:
        yield c


def login(c, pw="correct horse battery"):
    return c.post("/api/login", json={"password": pw})


def test_everything_is_locked_until_login(hosted):
    assert hosted.get("/api/profile").status_code == 401
    assert hosted.get("/api/jobs").status_code == 401
    assert hosted.post("/api/jobs/1/apply").status_code == 401
    assert hosted.get("/api/files/cv/anything.pdf").status_code == 401
    r = hosted.get("/")
    assert r.status_code in (302, 307) and r.headers["location"] == "/login"
    assert hosted.get("/login").status_code == 200
    assert hosted.get("/healthz").json() == {"ok": True}                 # health checks must work without a password
    assert hosted.get("/api/me").json() == {"auth_required": True, "logged_in": False}


def test_wrong_password_is_rejected_and_right_one_unlocks(hosted):
    assert login(hosted, "nope").status_code == 401
    r = login(hosted)
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert "correct horse" not in r.headers["set-cookie"]                 # the password is never in the cookie
    assert hosted.get("/api/profile").status_code == 200
    assert hosted.get("/api/me").json()["logged_in"] is True
    assert hosted.get("/").status_code == 200


def test_brute_force_is_throttled(hosted):
    for _ in range(5):
        assert login(hosted, "wrong").status_code == 401
    r = login(hosted, "wrong")
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert login(hosted).status_code == 429                               # even the right password waits out the lockout


def test_logout_locks_again(hosted):
    login(hosted)
    hosted.post("/api/logout")
    assert hosted.get("/api/profile").status_code == 401


def test_forged_and_expired_cookies_fail(hosted):
    for bad in ["", "garbage", "v1.9999999999.deadbeef", "v1.1.abc", "v2.9999999999." + "0" * 64]:
        hosted.cookies.set(auth.COOKIE, bad)
        assert hosted.get("/api/profile").status_code == 401
    assert auth.valid_token(auth.make_token(now=1_000_000), now=1_000_100)
    assert not auth.valid_token(auth.make_token(now=1_000_000), now=1_000_000 + config.SESSION_DAYS * 86400 + 5)
    tok = auth.make_token()
    v, exp, sig = tok.split(".")
    assert not auth.valid_token(f"{v}.{int(exp) + 99999}.{sig}")          # extending the expiry breaks the signature


def test_security_headers_present(hosted):
    login(hosted)
    r = hosted.get("/api/profile")
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["cache-control"] == "no-store"
    assert r.headers["x-frame-options"] == "SAMEORIGIN"


def test_no_password_means_open_for_local_use(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "APP_PASSWORD", "")
    with TestClient(app) as c:
        assert c.get("/api/profile").status_code == 200
        assert c.get("/api/me").json() == {"auth_required": False, "logged_in": True}


@pytest.mark.parametrize("pw", ["", "short"])
def test_hosted_mode_refuses_to_start_without_a_real_password(tmp_db, monkeypatch, pw):
    monkeypatch.setattr(config, "HOSTED", True)
    monkeypatch.setattr(config, "APP_PASSWORD", pw)
    with pytest.raises(RuntimeError, match="APP_PASSWORD"):
        with TestClient(app):
            pass
