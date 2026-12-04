"""Bank sync tests against a fake Plaid (no network)."""
import json
import os

import pytest

from app import bank, create_app
from app import db as dbm
from app.plaid import PlaidClient, PlaidError

SEED = os.path.join(os.path.dirname(__file__), "..", "seed", "seed_data.json")


class FakePlaid:
    def __init__(self):
        self.calls = []
        self.pages = []           # list of /transactions/sync responses, served in order
        self.fail_sync = None

    def __call__(self, client, path, body):
        self.calls.append((path, body))
        if path == "/link/token/create":
            return {"link_token": "link-sandbox-" + ("update" if "access_token" in body else "new")}
        if path == "/item/public_token/exchange":
            return {"access_token": "access-sandbox-SECRET", "item_id": "item-1"}
        if path == "/accounts/get":
            return {"accounts": [
                {"account_id": "acc-chk", "name": "Checking", "mask": "1234", "type": "depository",
                 "subtype": "checking", "balances": {"current": 2500.5, "available": 2400}},
                {"account_id": "acc-cc", "name": "Credit Card", "mask": "9999", "type": "credit",
                 "subtype": "credit card", "balances": {"current": 812.3, "available": None}}]}
        if path == "/transactions/sync":
            if self.fail_sync:
                raise PlaidError(self.fail_sync, "Log in again")
            return self.pages.pop(0) if self.pages else {"added": [], "modified": [], "removed": [],
                                                         "next_cursor": body.get("cursor") or "c0",
                                                         "has_more": False}
        if path == "/item/remove":
            return {}
        raise AssertionError(path)


def txn(tid, d, name, amount, acct="acc-chk", pending=False, merchant=None):
    return {"transaction_id": tid, "account_id": acct, "date": d, "name": name,
            "merchant_name": merchant, "amount": amount, "pending": pending}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    if not os.path.exists(SEED):
        pytest.skip("seed_data.json not present")
    fake = FakePlaid()
    monkeypatch.setattr(PlaidClient, "post", lambda self, path, body: fake(self, path, body))
    app = create_app({"DATABASE": str(tmp_path / "t.db"), "SEED_FILE": SEED, "APP_PASSWORD": "",
                      "SECRET_KEY": "a-real-secret-key-for-tests", "PLAID_CLIENT_ID": "cid",
                      "PLAID_SECRET": "sec", "PLAID_ENV": "sandbox"})
    return app, app.test_client(), fake


def q(app, sql, *a):
    with app.app_context():
        return dbm.get_db().execute(sql, a).fetchall()


def test_not_configured_shows_setup(tmp_path):
    if not os.path.exists(SEED):
        pytest.skip()
    app = create_app({"DATABASE": str(tmp_path / "t.db"), "SEED_FILE": SEED, "APP_PASSWORD": ""})
    page = app.test_client().get("/bank/").get_data(as_text=True)
    assert "dashboard.plaid.com" in page
    assert app.test_client().post("/bank/link-token").status_code == 400


def test_weak_secret_key_blocks_linking(env):
    app, c, fake = env
    app.config["SECRET_KEY"] = "change-me"
    assert c.post("/bank/link-token").status_code == 400
    assert "Set a SECRET_KEY" in c.get("/bank/").get_data(as_text=True)


def test_link_sync_review_and_rules(env):
    app, c, fake = env
    assert c.post("/bank/link-token").json["link_token"] == "link-sandbox-new"
    fake.pages = [
        {"added": [txn("t1", "2026-11-21", "ACH DEBIT COMCAST 8155", 120.0),
                   txn("t2", "2026-11-21", "PAYROLL ACME CORP", -2100.0),
                   txn("t3", "2026-11-22", "PENDING THING", 9.99, pending=True)],
         "modified": [], "removed": [], "next_cursor": "c1", "has_more": True},
        {"added": [txn("t4", "2026-11-23", "TARGET 1234", 45.5, acct="acc-cc", merchant="Target")],
         "modified": [], "removed": [], "next_cursor": "c2", "has_more": False}]
    r = c.post("/bank/exchange", json={"public_token": "public-x",
                                       "metadata": {"institution": {"institution_id": "ins_127990", "name": "U.S. Bank"}}})
    assert r.json == {"ok": True}
    item = q(app, "SELECT * FROM bank_items")[0]
    assert item["cursor"] == "c2" and item["institution_name"] == "U.S. Bank"
    assert "SECRET" not in item["access_token_enc"]                    # stored encrypted
    # First link sets the start date to the day after the last pay period (Dec 4 2026), so these
    # November transactions, already covered by the imported history, are set aside...
    assert {r["status"] for r in q(app, "SELECT * FROM bank_txns")} == {"skipped"}
    assert "COMCAST" not in c.get("/bank/review").get_data(as_text=True)
    # ...moving the start date earlier brings them back for review.
    c.post("/bank/start-date", data={"start_date": "2026-11-01"})
    accts = {r["account_id"]: r["include"] for r in q(app, "SELECT * FROM bank_accounts")}
    assert accts == {"acc-chk": 1, "acc-cc": 0}                       # credit card skipped by default
    assert {r["transaction_id"] for r in q(app, "SELECT * FROM bank_txns")} == {"t1", "t2", "t4"}  # pending skipped
    link = [b for p, b in fake.calls if p == "/link/token/create"][0]
    assert link["account_filters"] == {"depository": {"account_subtypes": ["checking", "savings"]}}
    page = c.get("/bank/review").get_data(as_text=True)
    assert "TARGET" not in page and "Target" not in page              # skipped account hidden from review

    page = c.get("/bank/review").get_data(as_text=True)
    assert "COMCAST" in page and "money in" in page

    comcast = q(app, "SELECT id FROM payees WHERE name = 'Comcast'")[0]["id"]
    daddy = q(app, "SELECT id FROM people WHERE name = 'Daddy'")[0]["id"]
    period = q(app, "SELECT id FROM periods WHERE date = '2026-11-20'")[0]["id"]
    ids = {r["transaction_id"]: r["id"] for r in q(app, "SELECT * FROM bank_txns")}
    before = q(app, "SELECT COALESCE(SUM(amount),0) s FROM payments WHERE period_id = ?", period)[0]["s"]
    c.post("/bank/review", data={
        "txn": [ids["t1"], ids["t2"], ids["t4"]],
        f"ok_{ids['t1']}": "on", f"action_{ids['t1']}": "payee", f"target_{ids['t1']}": comcast,
        f"period_{ids['t1']}": period, f"remember_{ids['t1']}": "on", f"rule_{ids['t1']}": "comcast",
        f"ok_{ids['t2']}": "on", f"action_{ids['t2']}": "paycheck", f"target_{ids['t2']}": daddy,
        f"period_{ids['t2']}": period,
        f"action_{ids['t4']}": "payee", f"period_{ids['t4']}": period})        # t4 not ticked
    after = q(app, "SELECT COALESCE(SUM(amount),0) s FROM payments WHERE period_id = ?", period)[0]["s"]
    assert after - before == pytest.approx(120.0)
    statuses = {r["transaction_id"]: r["status"] for r in q(app, "SELECT * FROM bank_txns")}
    assert statuses == {"t1": "approved", "t2": "approved", "t4": "new"}
    rule = q(app, "SELECT * FROM bank_rules")[0]
    assert rule["pattern"] == "COMCAST" and rule["payee_id"] == comcast

    # Next sync: rule auto-suggests and pre-ticks
    fake.pages = [{"added": [txn("t5", "2026-12-04", "COMCAST CABLE COMM", 120.0)],
                   "modified": [], "removed": [], "next_cursor": "c3", "has_more": False}]
    c.post("/bank/sync")
    with app.app_context():
        conn = dbm.get_db()
        t5 = conn.execute("SELECT * FROM bank_txns WHERE transaction_id = 't5'").fetchone()
        s = bank.suggest(conn, t5)
    assert s["action"] == "payee" and s["payee_id"] == comcast
    # t5 is after the last pay period -> "New pay period" gets created on approve
    n_periods = len(q(app, "SELECT * FROM periods"))
    c.post("/bank/review", data={"txn": [t5["id"]], f"ok_{t5['id']}": "on", f"action_{t5['id']}": "payee",
                                  f"target_{t5['id']}": comcast, f"period_{t5['id']}": "auto"})
    assert len(q(app, "SELECT * FROM periods")) == n_periods + 1
    assert q(app, "SELECT p.date FROM bank_txns t JOIN periods p ON p.id = t.period_id "
                  "WHERE transaction_id = 't5'")[0]["date"] == "2026-12-04"

    # Undo the Comcast payment
    c.post(f"/bank/review/{ids['t1']}/undo")
    assert q(app, "SELECT COALESCE(SUM(amount),0) s FROM payments WHERE period_id = ?", period)[0]["s"] == pytest.approx(before)
    assert q(app, "SELECT status FROM bank_txns WHERE transaction_id = 't1'")[0]["status"] == "new"


def test_paycheck_creates_and_undoes(env):
    app, c, fake = env
    fake.pages = [{"added": [txn("p1", "2026-12-05", "PAYROLL", -2000.0)], "modified": [], "removed": [],
                   "next_cursor": "c1", "has_more": False}]
    c.post("/bank/exchange", json={"public_token": "x", "metadata": {}})
    with app.app_context():
        conn = dbm.get_db()
        pid = conn.execute("INSERT INTO periods(date) VALUES ('2026-12-04')").lastrowid
        mommy = conn.execute("SELECT id FROM people WHERE name = 'Mommy'").fetchone()["id"]
        conn.commit()
    t = q(app, "SELECT * FROM bank_txns")[0]
    c.post("/bank/review", data={"only": t["id"], f"action_{t['id']}": "paycheck",
                                  f"target_{t['id']}": mommy, f"period_{t['id']}": pid})
    pc = q(app, "SELECT * FROM paychecks WHERE period_id = ?", pid)[0]
    assert pc["gross"] == 2000 and pc["transferred"] == 1900 and pc["retained"] == 100   # 5% default
    c.post(f"/bank/review/{t['id']}/undo")
    assert q(app, "SELECT * FROM paychecks WHERE period_id = ?", pid) == []


def test_removed_and_modified(env):
    app, c, fake = env
    fake.pages = [{"added": [txn("a", "2026-11-25", "SHOP", 10.0), txn("b", "2026-11-25", "SHOP2", 5.0)],
                   "modified": [], "removed": [], "next_cursor": "c1", "has_more": False}]
    c.post("/bank/exchange", json={"public_token": "x", "metadata": {}})
    fake.pages = [{"added": [], "modified": [txn("a", "2026-11-26", "SHOP", 12.0)],
                   "removed": [{"transaction_id": "b"}], "next_cursor": "c2", "has_more": False}]
    c.post("/bank/sync")
    rows = q(app, "SELECT * FROM bank_txns")
    assert len(rows) == 1 and rows[0]["amount"] == 12.0 and rows[0]["date"] == "2026-11-26"


def test_login_required_marks_reconnect(env):
    app, c, fake = env
    c.post("/bank/exchange", json={"public_token": "x", "metadata": {"institution": {"name": "U.S. Bank"}}})
    fake.fail_sync = "ITEM_LOGIN_REQUIRED"
    c.post("/bank/sync")
    assert q(app, "SELECT status FROM bank_items")[0]["status"] == "reconnect"
    assert "needs you to log in again" in c.get("/bank/").get_data(as_text=True)
    fake.fail_sync = None
    assert c.post("/bank/link-token", json={"item": 1}).json["link_token"] == "link-sandbox-update"
    c.post("/bank/reconnected/1")
    assert q(app, "SELECT status FROM bank_items")[0]["status"] == "ok"


def test_disconnect_counts_slot(env):
    app, c, fake = env
    c.post("/bank/exchange", json={"public_token": "x", "metadata": {}})
    c.post("/bank/items/1/remove")
    assert q(app, "SELECT * FROM bank_items") == []
    assert "1 of 10" in c.get("/bank/").get_data(as_text=True)
    assert any(p == "/item/remove" for p, _ in fake.calls)


def test_clean_name():
    assert bank.clean_name("ACH DEBIT COMCAST 8155 400 #12345") == "COMCAST"
    assert bank.clean_name("PAYROLL ACME CORP PPD ID: 99") == "PAYROLL ACME CORP"


def test_guess_payee(env):
    app, c, fake = env
    with app.app_context():
        conn = dbm.get_db()
        names = {r["id"]: r["name"] for r in conn.execute("SELECT * FROM payees")}
        g = lambda n: names.get(bank.guess_payee(conn, {"name": n, "merchant": ""}))
        assert g("ACH DEBIT COMCAST 8155") == "Comcast"
        assert g("ELECTRONIC PMT NICOR GAS") == "Nicor Gas"
        assert g("HOME DEPOT 4521") == "Home Depot"
        assert g("MORTGAGE PMT RKT") == "Mortgage"
        assert g("RANDOM CAFE") is None



def test_start_date_and_start_over(env):
    app, c, fake = env
    fake.pages = [{"added": [txn("x1", "2026-11-21", "COMCAST", 176.63),
                             txn("x2", "2026-11-20", "PAYMENT FROM MARIANO", -3738.07),
                             txn("x3", "2026-12-08", "NICOR GAS", 50.0)],
                   "modified": [], "removed": [], "next_cursor": "c1", "has_more": False}]
    c.post("/bank/exchange", json={"public_token": "x", "metadata": {"institution": {"name": "U.S. Bank"}}})
    expected = json.load(open(SEED))["expected"]
    with app.app_context():
        conn = dbm.get_db()
        assert dbm.get_setting(conn, "bank_start_date") == "2026-12-04"
    st = {r["transaction_id"]: r["status"] for r in q(app, "SELECT * FROM bank_txns")}
    assert st == {"x1": "skipped", "x2": "skipped", "x3": "new"}
    # Simulate the double-count: approve the two old ones on top of the imported history
    c.post("/bank/start-date", data={"start_date": "2026-11-01"})
    ids = {r["transaction_id"]: r["id"] for r in q(app, "SELECT * FROM bank_txns")}
    comcast = q(app, "SELECT id FROM payees WHERE name = 'Comcast'")[0]["id"]
    nov20 = q(app, "SELECT id FROM periods WHERE date = '2026-11-20'")[0]["id"]
    c.post("/bank/review", data={"only": ids["x1"], f"action_{ids['x1']}": "payee",
                                  f"target_{ids['x1']}": comcast, f"period_{ids['x1']}": nov20})
    c.post("/bank/review", data={"only": ids["x2"], f"action_{ids['x2']}": "paycheck",
                                  f"target_{ids['x2']}": 1, f"period_{ids['x2']}": nov20})
    with app.app_context():
        assert dbm.total_savings(dbm.get_db()) != pytest.approx(expected["total_savings"], abs=0.005)
    # Fix 1: start date takes them back out, exactly
    c.post("/bank/start-date", data={"start_date": "2026-12-04"})
    with app.app_context():
        assert dbm.total_savings(dbm.get_db()) == pytest.approx(expected["total_savings"], abs=0.005)
    # Fix 2: start over keeps the bank link and password, restores the sheet
    c.post("/settings/password", data={"new_password": "keepthispass1", "confirm_password": "keepthispass1"})
    c.post("/settings/start-over", data={"confirm": "nope"})
    assert q(app, "SELECT COUNT(*) n FROM bank_items")[0]["n"] == 1
    r = c.post("/settings/start-over", data={"confirm": "start over"}, follow_redirects=True)
    assert "Started over" in r.get_data(as_text=True)
    with app.app_context():
        conn = dbm.get_db()
        assert dbm.total_savings(conn) == pytest.approx(expected["total_savings"], abs=0.005)
        assert sum(d["left"] for d in dbm.debt_rows(conn)) == pytest.approx(expected["debt_total"], abs=0.005)
        assert dbm.get_setting(conn, "password_hash")
        assert dbm.get_setting(conn, "plaid_items_created") == "1"
    st = {r["transaction_id"]: r["status"] for r in q(app, "SELECT * FROM bank_txns")}
    assert st == {"x1": "skipped", "x2": "skipped", "x3": "new"}
