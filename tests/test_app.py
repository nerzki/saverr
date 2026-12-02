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
