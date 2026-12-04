"""Login attempt limits and two-step login."""
import base64
import os
import time

import pytest

from app import create_app
from app import db as dbm
from app import security as sec

SEED = os.path.join(os.path.dirname(__file__), "..", "seed", "seed_data.json")


@pytest.fixture()
def app(tmp_path):
    return create_app({"DATABASE": str(tmp_path / "t.db"), "SEED_FILE": "", "APP_PASSWORD": "ownerpassword1",
                       "SECRET_KEY": "test-secret-key-123"})


def login(c, pw, ip="1.2.3.4"):
    return c.post("/login", data={"password": pw}, environ_base={"REMOTE_ADDR": ip})


def test_totp_rfc6238_vectors():
    s = base64.b32encode(b"12345678901234567890").decode()
    assert sec.totp_now(s, 59) == "287082"
    assert sec.totp_now(s, 1111111109) == "081804"
    assert sec.totp_check(s, "287082", at=59) == 1
    assert sec.totp_check(s, "287082", last_counter=1, at=59) is None        # no reuse
    assert sec.totp_check(s, "000000", at=59) is None


def test_lockout_after_five_wrong(app):
    c = app.test_client()
    for _ in range(4):
        assert login(c, "wrong").status_code == 200
    r = login(c, "wrong")
    assert "try again in 15 minutes" in r.get_data(as_text=True)
    r = login(c, "ownerpassword1")                       # right password, still locked
    assert r.status_code == 429
    assert login(app.test_client(), "ownerpassword1", ip="5.6.7.8").status_code == 302   # other address fine
    with app.app_context():                               # 15 minutes later
        conn = dbm.get_db()
        conn.execute("UPDATE login_attempts SET ts = ts - 16 * 60")
        conn.commit()
    assert login(c, "ownerpassword1").status_code == 302


def test_trust_proxy_uses_forwarded_address(tmp_path):
    app = create_app({"DATABASE": str(tmp_path / "t.db"), "SEED_FILE": "", "APP_PASSWORD": "ownerpassword1",
                      "TRUST_PROXY": True})
    c = app.test_client()
    for _ in range(5):
        c.post("/login", data={"password": "x"}, headers={"X-Forwarded-For": "9.9.9.9"})
    assert c.post("/login", data={"password": "ownerpassword1"},
                  headers={"X-Forwarded-For": "9.9.9.9"}).status_code == 429
    # a visitor can't dodge the limit by adding a fake address in front
    assert c.post("/login", data={"password": "ownerpassword1"},
                  headers={"X-Forwarded-For": "1.1.1.1, 9.9.9.9"}).status_code == 429
    assert c.post("/login", data={"password": "ownerpassword1"},
                  headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 302


def _enable(c, role="admin"):
    page = c.get(f"/settings/2fa/setup?role={role}").get_data(as_text=True)
    with c.session_transaction() as s:
        secret = s["tf_setup"][role]
    assert "Can't scan?" in page
    bad = c.post("/settings/2fa/setup", data={"role": role, "code": "000000"})
    assert "didn" in bad.get_data(as_text=True)
    r = c.post("/settings/2fa/setup", data={"role": role, "code": sec.totp_now(secret, time.time() - 30)})
    codes = [l.strip() for l in r.get_data(as_text=True).split("<pre class=\"codes\">")[1].split("</pre>")[0].split()]
    assert len(codes) == 8
    return secret, codes


def test_two_step_login(app):
    owner = app.test_client()
    login(owner, "ownerpassword1")
    secret, codes = _enable(owner)
    assert owner.get("/settings").status_code == 200        # the browser that set it up stays in

    c = app.test_client()
    r = login(c, "ownerpassword1")
    assert r.headers["Location"].startswith("/login/code")
    assert c.get("/").status_code == 302                   # password alone isn't enough
    assert c.post("/login/code", data={"code": "123456"}, environ_base={"REMOTE_ADDR": "1.2.3.4"}).status_code == 200
    r = c.post("/login/code", data={"code": sec.totp_now(secret), "remember": "on"},
               environ_base={"REMOTE_ADDR": "1.2.3.4"})
    assert r.status_code == 302 and "saverr_trusted_admin" in r.headers.get("Set-Cookie", "")
    assert c.get("/").status_code == 200
    # remembered device: next login skips the code
    c.get("/logout")
    assert login(c, "ownerpassword1").headers["Location"] == "/"
    # a recovery code works once
    d = app.test_client()
    login(d, "ownerpassword1")
    assert d.post("/login/code", data={"code": codes[0]}).status_code == 302
    e = app.test_client()
    login(e, "ownerpassword1")
    assert e.post("/login/code", data={"code": codes[0]}).status_code == 200
    # turning it off needs the password
    owner.post("/settings/2fa/off", data={"role": "admin", "password": "nope"})
    with app.app_context():
        assert sec.twofa_enabled(dbm.get_db(), "admin")
    owner.post("/settings/2fa/off", data={"role": "admin", "password": "ownerpassword1"})
    with app.app_context():
        assert not sec.twofa_enabled(dbm.get_db(), "admin")
    assert c.get("/").status_code == 302                   # other sessions logged out by the change


def test_guest_two_step_and_reset(tmp_path, monkeypatch):
    cfg = {"DATABASE": str(tmp_path / "t.db"), "SEED_FILE": "", "APP_PASSWORD": "ownerpassword1",
           "SECRET_KEY": "test-secret-key-123"}
    app = create_app(cfg)
    owner = app.test_client()
    login(owner, "ownerpassword1")
    owner.post("/settings/guest", data={"guest_password": "guestpassword1", "guest_confirm": "guestpassword1"})
    secret, _ = _enable(owner, "guest")
    g = app.test_client()
    assert login(g, "guestpassword1").headers["Location"].startswith("/login/code")
    assert g.post("/login/code", data={"code": sec.totp_now(secret)}).status_code == 302
    assert g.get("/").status_code == 200 and g.get("/settings").status_code == 302   # still view-only
    monkeypatch.setenv("RESET_2FA", "true")
    app2 = create_app(cfg)
    assert login(app2.test_client(), "guestpassword1").headers["Location"] == "/"
    assert g.get("/").status_code == 302


def test_qr_code_when_segno_installed(app):
    pytest.importorskip("segno")
    c = app.test_client()
    login(c, "ownerpassword1")
    assert "<svg" in c.get("/settings/2fa/setup?role=admin").get_data(as_text=True)


def test_security_headers(app):
    r = app.test_client().get("/login")
    assert r.headers["X-Frame-Options"] == "DENY" and r.headers["X-Content-Type-Options"] == "nosniff"


def test_short_passwords_refused(app):
    c = app.test_client()
    login(c, "ownerpassword1")
    c.post("/settings/password", data={"current_password": "ownerpassword1", "new_password": "elevenchars",
                                        "confirm_password": "elevenchars"})
    assert login(app.test_client(), "ownerpassword1", ip="7.7.7.7").status_code == 302
