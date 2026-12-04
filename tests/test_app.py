"""Checks that the imported history matches the Google Sheet to the cent,
and that entering a pay period through the form works."""
import json
import os

import pytest

from app import create_app
from app import db as dbm

SEED = os.path.join(os.path.dirname(__file__), "..", "seed", "seed_data.json")
needs_seed = pytest.mark.skipif(not os.path.exists(SEED), reason="seed_data.json not present (kept out of git)")


@pytest.fixture()
def app(tmp_path):
    return create_app({"DATABASE": str(tmp_path / "t.db"), "SEED_FILE": SEED,
                       "APP_PASSWORD": "", "TESTING": True})


@needs_seed
def test_totals_match_sheet(app):
    expected = json.load(open(SEED))["expected"]
    with app.app_context():
        conn = dbm.get_db()
        periods = dbm.period_rows(conn)
        assert dbm.total_savings(conn, periods) == pytest.approx(expected["total_savings"], abs=0.005)
        got = {p["date"]: p["savings"] for p in periods if p["counted"]}
        for d, v in expected["period_savings"].items():
            assert got[d] == pytest.approx(v, abs=0.006), d
        debts = dbm.debt_rows(conn)
        assert sum(d["left"] for d in debts) == pytest.approx(expected["debt_total"], abs=0.005)


@needs_seed
def test_pages_load(app):
    c = app.test_client()
    for url in ["/", "/periods", "/periods?year=all", "/debts", "/payees", "/reports",
                "/settings", "/periods/new", "/periods/1", "/export.csv", "/export-payments.csv"]:
        assert c.get(url).status_code == 200, url


@needs_seed
def test_enter_pay_period(app):
    c = app.test_client()
    r = c.post("/periods/new", data={"date": "2026-12-04"})
    pid = int(r.headers["Location"].rsplit("/", 1)[1])
    with app.app_context():
        conn = dbm.get_db()
        payee = conn.execute("SELECT id FROM payees WHERE name = 'Mortgage'").fetchone()["id"]
    c.post(f"/periods/{pid}", data={
        "date": "2026-12-04", "pc1_gross": "3000", "pc1_pct": "10", "pc1_transferred": "",
        "pc2_gross": "2000", "pc2_pct": "5", "pc2_transferred": "1900",
        f"pay_{payee}": "1000+250.50", "other_amount": "100", "other_note": "gift"})
    with app.app_context():
        p = next(x for x in dbm.period_rows(dbm.get_db()) if x["id"] == pid)
    assert p["income"] == 2700 + 1900 + 100
    assert p["expenses"] == 1250.50
    assert p["savings"] == 4700 - 1250.50


@needs_seed
def test_login_required(tmp_path):
    app = create_app({"DATABASE": str(tmp_path / "t.db"), "SEED_FILE": SEED, "APP_PASSWORD": "pw"})
    c = app.test_client()
    assert c.get("/").status_code == 302
    assert c.post("/login", data={"password": "nope"}).status_code == 200
    assert c.post("/login", data={"password": "pw"}).status_code == 302
    assert c.get("/").status_code == 200


def test_parse_amounts():
    assert dbm.parse_amounts("962.44+636.22") == [962.44, 636.22]
    assert dbm.parse_amounts("$1,200") == [1200.0]
    assert dbm.parse_amounts("") == []
    with pytest.raises(ValueError):
        dbm.parse_amounts("abc")


def _login(c, pw):
    return c.post("/login", data={"password": pw})


@needs_seed
def test_change_password(tmp_path):
    app = create_app({"DATABASE": str(tmp_path / "t.db"), "SEED_FILE": SEED, "APP_PASSWORD": "envpass1"})
    a, b = app.test_client(), app.test_client()
    assert _login(a, "envpass1").status_code == 302
    assert _login(b, "envpass1").status_code == 302
    # wrong current password, too short, mismatch: all refused
    for data in [{"current_password": "nope", "new_password": "newpassword99", "confirm_password": "newpassword99"},
                 {"current_password": "envpass1", "new_password": "short", "confirm_password": "short"},
                 {"current_password": "envpass1", "new_password": "newpassword99", "confirm_password": "newpassword98"}]:
        a.post("/settings/password", data=data)
        assert _login(app.test_client(), "envpass1").status_code == 302
    a.post("/settings/password", data={"current_password": "envpass1", "new_password": "newpassword99",
                                        "confirm_password": "newpassword99"})
    assert a.get("/").status_code == 200           # the browser that changed it stays logged in
    assert b.get("/").status_code == 302           # every other browser is logged out
    assert _login(app.test_client(), "envpass1").status_code == 200   # old password no longer works
    assert _login(app.test_client(), "newpassword99").status_code == 302


@needs_seed
def test_reset_password_env(tmp_path, monkeypatch):
    cfg = {"DATABASE": str(tmp_path / "t.db"), "SEED_FILE": SEED, "APP_PASSWORD": "envpass1"}
    c = create_app(cfg).test_client()
    _login(c, "envpass1")
    c.post("/settings/password", data={"current_password": "envpass1", "new_password": "newpassword99",
                                        "confirm_password": "newpassword99"})
    monkeypatch.setenv("RESET_PASSWORD", "true")
    app2 = create_app(cfg)
    assert _login(app2.test_client(), "envpass1").status_code == 302
    assert _login(app2.test_client(), "newpassword99").status_code == 200


@needs_seed
def test_set_password_when_none(tmp_path):
    app = create_app({"DATABASE": str(tmp_path / "t.db"), "SEED_FILE": SEED, "APP_PASSWORD": ""})
    c = app.test_client()
    assert c.get("/").status_code == 200
    c.post("/settings/password", data={"new_password": "brandnewpass1", "confirm_password": "brandnewpass1"})
    assert app.test_client().get("/").status_code == 302
    assert _login(app.test_client(), "brandnewpass1").status_code == 302


@needs_seed
def test_spreadsheet_matches_sheet(app):
    expected = json.load(open(SEED))["expected"]
    c = app.test_client()
    for tab in ["", "liquidation", "expenses", "paychecks", "debts", "expenses?empty=show",
                "liquidation?year=2019"]:
        assert c.get(f"/spreadsheet/{tab}").status_code == 200, tab
    page = c.get("/spreadsheet/liquidation").get_data(as_text=True)
    assert "Jun-22-2018" in page and "Nov 2026" in page
    assert f"${expected['total_savings']:,.2f}" in page
    assert f"${expected['debt_total']:,.2f}" in c.get("/spreadsheet/debts").get_data(as_text=True)
    csv_text = c.get("/spreadsheet/liquidation.csv").get_data(as_text=True)
    lines = {l.split(",")[0]: l.split(",") for l in csv_text.splitlines() if l}
    for d, v in list(expected["period_savings"].items())[:50]:
        assert abs(float(lines[d][3]) - v) < 0.011, d   # both sides rounded to cents
    for t in ["expenses", "paychecks", "debts"]:
        assert c.get(f"/spreadsheet/{t}.csv").status_code == 200


@needs_seed
def test_default_retain_pct_from_latest_paycheck(app):
    with app.app_context():
        pcts = [r["default_retain_pct"] for r in dbm.get_db().execute("SELECT * FROM people ORDER BY id")]
    assert pcts == [5.0, 5.0]


@needs_seed
def test_retain_pct_carries_forward(app):
    c = app.test_client()
    with app.app_context():
        conn = dbm.get_db()
        conn.execute("UPDATE people SET default_retain_pct = 10")   # Settings value is only a fallback
        conn.commit()
    # Nov 20 2026 paychecks used 5% -> next pay period starts at 5
    r = c.post("/periods/new", data={"date": "2026-12-04"})
    pid = int(r.headers["Location"].rsplit("/", 1)[1])
    page = c.get(f"/periods/{pid}").get_data(as_text=True)
    assert 'name="pc1_pct" class="pct" inputmode="decimal" value="5"' in page
    # Enter this paycheck at 7%; the following pay period then starts at 7
    c.post(f"/periods/{pid}", data={"date": "2026-12-04", "pc1_gross": "2000", "pc1_pct": "7",
                                    "pc1_transferred": "", "pc2_gross": "", "pc2_pct": "", "pc2_transferred": ""})
    with app.app_context():
        conn = dbm.get_db()
        assert dbm.retain_pct_for(conn, 1, "2026-12-18") == 7
        assert dbm.retain_pct_for(conn, 2, "2026-12-18") == 5       # Mommy unchanged
        k = conn.execute("SELECT * FROM paychecks WHERE period_id = ?", (pid,)).fetchone()
    assert k["transferred"] == 1860 and k["retained"] == 140
    r = c.post("/periods/new", data={"date": "2026-12-18"})
    nxt = int(r.headers["Location"].rsplit("/", 1)[1])
    assert 'name="pc1_pct" class="pct" inputmode="decimal" value="7"' in c.get(f"/periods/{nxt}").get_data(as_text=True)


@needs_seed
def test_qip_bonus(app):
    c = app.test_client()
    r = c.post("/periods/new", data={"date": "2026-12-04"})
    pid = int(r.headers["Location"].rsplit("/", 1)[1])
    # Mommy: net pay 3,594.11 including a QIP of 1,662.28 gross -> net QIP 1,163.60, pay 2,430.51
    c.post(f"/periods/{pid}", data={"date": "2026-12-04",
                                    "pc1_gross": "3738.07", "pc1_pct": "5", "pc1_transferred": "",
                                    "pc2_gross": "", "pc2_net": "3594.11", "pc2_qip": "1662.28",
                                    "pc2_pct": "5", "pc2_transferred": ""})
    with app.app_context():
        conn = dbm.get_db()
        k = conn.execute("SELECT * FROM paychecks WHERE period_id = ? AND person_id = 2", (pid,)).fetchone()
        p = next(x for x in dbm.period_rows(conn) if x["id"] == pid)
    assert k["qip_net"] == 1163.60 and k["gross"] == 2430.51 and k["net_pay"] == 3594.11
    assert k["transferred"] == 2308.98                                  # 95% of 2,430.51
    assert p["income"] == pytest.approx(round(3738.07 * 0.95, 2) + 2308.98, abs=0.02)   # QIP not counted
    assert p["qip"] == 1163.60
    page = c.get(f"/periods/{pid}").get_data(as_text=True)
    assert 'value="1662.28"' in page and "QIP $1,163.60 not counted" in page
    sheet = c.get("/spreadsheet/paychecks?year=2026").get_data(as_text=True)
    assert "Net QIP" in sheet and "$1,163.60" in sheet
    assert "Net QIP" in c.get("/spreadsheet/paychecks.csv").get_data(as_text=True)
    assert "$1,163.60" in c.get("/reports?year=2026").get_data(as_text=True)
    # Re-saving without the net pay keeps pay as typed and the QIP on top
    c.post(f"/periods/{pid}", data={"date": "2026-12-04", "pc2_gross": "2430.51", "pc2_qip": "1662.28",
                                    "pc2_pct": "5", "pc2_transferred": ""})
    with app.app_context():
        k = dbm.get_db().execute("SELECT * FROM paychecks WHERE period_id = ? AND person_id = 2", (pid,)).fetchone()
    assert k["gross"] == 2430.51 and k["net_pay"] == 3594.11


@needs_seed
def test_guest_read_only(tmp_path):
    app = create_app({"DATABASE": str(tmp_path / "t.db"), "SEED_FILE": SEED, "APP_PASSWORD": "adminpass1"})
    admin = app.test_client()
    _login(admin, "adminpass1")
    # guest password rules
    admin.post("/settings/guest", data={"guest_password": "short", "guest_confirm": "short"})
    admin.post("/settings/guest", data={"guest_password": "adminpass1", "guest_confirm": "adminpass1"})
    assert _login(app.test_client(), "short").status_code == 200
    admin.post("/settings/guest", data={"guest_password": "mommyviewonly1", "guest_confirm": "mommyviewonly1"})

    g = app.test_client()
    assert _login(g, "mommyviewonly1").status_code == 302
    ok = ["/", "/periods", "/periods/282", "/debts", "/reports", "/spreadsheet/", "/spreadsheet/expenses",
          "/spreadsheet/paychecks.csv", "/export.csv"]
    for url in ok:
        assert g.get(url).status_code == 200, url
    page = g.get("/periods/282").get_data(as_text=True)
    assert "<fieldset class=\"plain\" disabled>" in page and "Save pay period" not in page
    assert "Delete this pay period" not in page
    nav = g.get("/").get_data(as_text=True)
    assert "View only" in nav and ">Settings<" not in nav and "/bank/" not in nav and "New pay period" not in nav
    assert "Add a debt" not in g.get("/debts").get_data(as_text=True)
    for url in ["/settings", "/bank/", "/bank/review", "/payees", "/periods/new"]:
        r = g.get(url)
        assert r.status_code == 302 and r.headers["Location"].endswith("/"), url
    with app.app_context():
        before = dbm.total_savings(dbm.get_db())
    for url, data in [("/periods/282", {"date": "2026-11-20", "notes": "hacked"}),
                      ("/periods/282/delete", {}), ("/settings/password", {"new_password": "xxxxxxxxxxxx1", "confirm_password": "xxxxxxxxxxxx1"}),
                      ("/settings/guest", {"action": "off"}), ("/debts", {"action": "delete", "id": "1"}),
                      ("/settings/start-over", {"confirm": "START OVER"})]:
        assert g.post(url, data=data).status_code == 302, url
    with app.app_context():
        conn = dbm.get_db()
        assert dbm.total_savings(conn) == before
        assert conn.execute("SELECT notes FROM periods WHERE id = 282").fetchone()["notes"] == ""
        assert conn.execute("SELECT COUNT(*) FROM debts").fetchone()[0] == 6
    # admin still has full access; changing guest password logs the guest out
    assert admin.get("/settings").status_code == 200
    admin.post("/settings/guest", data={"guest_password": "mommyviewonly2", "guest_confirm": "mommyviewonly2"})
    assert g.get("/").status_code == 302
    assert _login(app.test_client(), "mommyviewonly2").status_code == 302
    admin.post("/settings/guest", data={"action": "off"})
    assert _login(app.test_client(), "mommyviewonly2").status_code == 200
