"""SQLite storage and all money calculations.

Every total in the app is computed here from the raw entries, so there are no
copied formulas that can drift out of line the way spreadsheet cells can.
"""
import json
import sqlite3
from collections import OrderedDict
from datetime import date, datetime, timedelta

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
    default_retain_pct REAL NOT NULL DEFAULT 10);
CREATE TABLE IF NOT EXISTS payees (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
    active INTEGER NOT NULL DEFAULT 1, sort INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS periods (
    id INTEGER PRIMARY KEY, date TEXT NOT NULL UNIQUE, notes TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS paychecks (
    id INTEGER PRIMARY KEY,
    period_id INTEGER NOT NULL REFERENCES periods(id) ON DELETE CASCADE,
    person_id INTEGER NOT NULL REFERENCES people(id),
    gross REAL NOT NULL, transferred REAL NOT NULL, retained REAL NOT NULL,
    net_pay REAL, qip_gross REAL, qip_net REAL);   -- QIP: quarterly bonus taken out of net pay
CREATE TABLE IF NOT EXISTS other_income (
    id INTEGER PRIMARY KEY,
    period_id INTEGER NOT NULL REFERENCES periods(id) ON DELETE CASCADE,
    amount REAL NOT NULL, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY,
    period_id INTEGER NOT NULL REFERENCES periods(id) ON DELETE CASCADE,
    payee_id INTEGER NOT NULL REFERENCES payees(id),
    amount REAL NOT NULL, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS debts (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
    payee_id INTEGER NOT NULL REFERENCES payees(id),
    start_date TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS debt_charges (
    id INTEGER PRIMARY KEY,
    debt_id INTEGER NOT NULL REFERENCES debts(id) ON DELETE CASCADE,
    amount REAL NOT NULL, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS bank_items (
    id INTEGER PRIMARY KEY, item_id TEXT NOT NULL UNIQUE, access_token_enc TEXT NOT NULL,
    institution_id TEXT NOT NULL DEFAULT '', institution_name TEXT NOT NULL DEFAULT '',
    cursor TEXT, status TEXT NOT NULL DEFAULT 'ok', last_error TEXT NOT NULL DEFAULT '',
    last_synced TEXT, created TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS bank_accounts (
    id INTEGER PRIMARY KEY,
    bank_item_id INTEGER NOT NULL REFERENCES bank_items(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL, mask TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT '', subtype TEXT NOT NULL DEFAULT '',
    current_balance REAL, available_balance REAL, include INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS bank_txns (
    id INTEGER PRIMARY KEY, transaction_id TEXT NOT NULL UNIQUE,
    account_id INTEGER NOT NULL REFERENCES bank_accounts(id) ON DELETE CASCADE,
    date TEXT NOT NULL, name TEXT NOT NULL, merchant TEXT NOT NULL DEFAULT '',
    amount REAL NOT NULL,                       -- Plaid sign: positive = money out
    status TEXT NOT NULL DEFAULT 'new',         -- new | approved | ignored
    action TEXT, payee_id INTEGER, person_id INTEGER, period_id INTEGER,
    payment_id INTEGER, other_income_id INTEGER, paycheck_id INTEGER,
    reviewed TEXT, applied_transferred REAL);
CREATE TABLE IF NOT EXISTS bank_rules (
    id INTEGER PRIMARY KEY, pattern TEXT NOT NULL UNIQUE,
    action TEXT NOT NULL,                        -- payee | paycheck | other_income | ignore
    payee_id INTEGER REFERENCES payees(id) ON DELETE CASCADE,
    person_id INTEGER REFERENCES people(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY, ip TEXT NOT NULL, ts REAL NOT NULL, ok INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_login_ip ON login_attempts(ip, ts);
CREATE INDEX IF NOT EXISTS ix_txn_status ON bank_txns(status, date);
CREATE INDEX IF NOT EXISTS ix_pay_period ON payments(period_id);
CREATE INDEX IF NOT EXISTS ix_pay_payee ON payments(payee_id);
CREATE INDEX IF NOT EXISTS ix_chk_period ON paychecks(period_id);
"""

DEFAULT_SETTINGS = {"opening_savings": "0", "savings_start_date": "1900-01-01",
                    "pay_frequency_days": "14", "qip_net_pct": "70"}


def connect(path):
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


MIGRATIONS = ["ALTER TABLE bank_txns ADD COLUMN applied_transferred REAL",
              "ALTER TABLE paychecks ADD COLUMN net_pay REAL",
              "ALTER TABLE paychecks ADD COLUMN qip_gross REAL",
              "ALTER TABLE paychecks ADD COLUMN qip_net REAL"]


def init_db(conn):
    conn.executescript(SCHEMA)
    for sql in MIGRATIONS:                     # add columns to databases made by older versions
        try:
            conn.execute(sql)
        except sqlite3.OperationalError:
            pass
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
    conn.commit()


def is_empty(conn):
    return conn.execute("SELECT COUNT(*) FROM periods").fetchone()[0] == 0


# ---------------------------------------------------------------- settings
def get_setting(conn, key):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else DEFAULT_SETTINGS.get(key)


def set_setting(conn, key, value):
    conn.execute("INSERT INTO settings(key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))


# ---------------------------------------------------------------- helpers
def money(x):
    return round(float(x or 0) + 0.0, 2)


def parse_amounts(text):
    """'962.44+636.22' -> [962.44, 636.22]; '$1,200' -> [1200.0]; '' -> []."""
    text = (text or "").replace("$", "").replace(",", "").replace(" ", "")
    if not text:
        return []
    out = []
    for part in text.split("+"):
        if part == "":
            continue
        out.append(round(float(part), 2))  # raises ValueError on bad input
    return out


def month_key(iso):
    return iso[:7]


def month_label(key):
    return datetime.strptime(key, "%Y-%m").strftime("%b %Y")


# ---------------------------------------------------------------- periods
def period_rows(conn):
    """All pay periods with income / expenses / savings, oldest first."""
    rows = conn.execute("""
        SELECT p.id, p.date, p.notes,
          COALESCE((SELECT SUM(transferred) FROM paychecks WHERE period_id = p.id), 0) AS transferred,
          COALESCE((SELECT SUM(gross) FROM paychecks WHERE period_id = p.id), 0) AS gross,
          COALESCE((SELECT SUM(retained) FROM paychecks WHERE period_id = p.id), 0) AS retained,
          COALESCE((SELECT SUM(qip_net) FROM paychecks WHERE period_id = p.id), 0) AS qip,
          COALESCE((SELECT SUM(amount) FROM other_income WHERE period_id = p.id), 0) AS other,
          COALESCE((SELECT SUM(amount) FROM payments WHERE period_id = p.id), 0) AS expenses
        FROM periods p ORDER BY p.date""").fetchall()
    start = get_setting(conn, "savings_start_date")
    out = []
    for r in rows:
        # Keep full precision (the sheet stores fractions of a cent); round for display only.
        income = r["transferred"] + r["other"]
        expenses = r["expenses"]
        out.append({
            "id": r["id"], "date": r["date"], "notes": r["notes"],
            "gross": r["gross"], "retained": r["retained"], "qip": r["qip"],
            "transferred": r["transferred"], "other": r["other"],
            "income": income, "expenses": expenses, "savings": income - expenses,
            "counted": r["date"] >= start,
        })
    return out


def monthly_rows(periods):
    months = OrderedDict()
    for p in periods:
        if not p["counted"]:
            continue
        m = months.setdefault(month_key(p["date"]), {
            "key": month_key(p["date"]), "label": month_label(month_key(p["date"])),
            "income": 0.0, "expenses": 0.0, "savings": 0.0, "periods": 0})
        m["income"] += p["income"]
        m["expenses"] += p["expenses"]
        m["savings"] += p["savings"]
        m["periods"] += 1
    for m in months.values():
        for k in ("income", "expenses", "savings"):
            m[k] = money(m[k])
    return list(months.values())


def total_savings(conn, periods=None):
    periods = periods if periods is not None else period_rows(conn)
    opening = float(get_setting(conn, "opening_savings"))
    return money(opening + sum(p["savings"] for p in periods if p["counted"]))


def retain_pct_for(conn, person_id, on_date):
    """The retain % to start a new paycheck with: whatever this person's previous paycheck
    used (so a change carries forward), or their Settings default if they have none."""
    row = conn.execute("""SELECT k.gross, k.retained FROM paychecks k JOIN periods p ON p.id = k.period_id
                          WHERE k.person_id = ? AND p.date < ? AND k.gross > 0
                          ORDER BY p.date DESC LIMIT 1""", (person_id, on_date)).fetchone()
    if row:
        return round(row["retained"] / row["gross"] * 100, 2)
    return conn.execute("SELECT default_retain_pct FROM people WHERE id = ?",
                        (person_id,)).fetchone()[0]


def next_period_date(conn):
    last = conn.execute("SELECT MAX(date) FROM periods").fetchone()[0]
    if not last:
        return date.today().isoformat()
    step = int(get_setting(conn, "pay_frequency_days") or 14)
    return (date.fromisoformat(last) + timedelta(days=step)).isoformat()


# ---------------------------------------------------------------- debts
def debt_rows(conn):
    debts = conn.execute("""
        SELECT d.*, y.name AS payee FROM debts d JOIN payees y ON y.id = d.payee_id
        ORDER BY d.closed, d.name""").fetchall()
    out = []
    for d in debts:
        charges = conn.execute("SELECT * FROM debt_charges WHERE debt_id = ? ORDER BY id",
                               (d["id"],)).fetchall()
        owed = money(sum(c["amount"] for c in charges))
        paid = money(conn.execute("""
            SELECT COALESCE(SUM(m.amount), 0) FROM payments m JOIN periods p ON p.id = m.period_id
            WHERE m.payee_id = ? AND p.date >= ?""", (d["payee_id"], d["start_date"])).fetchone()[0])
        left = money(owed - paid)
        out.append({"id": d["id"], "name": d["name"], "payee": d["payee"],
                    "payee_id": d["payee_id"], "start_date": d["start_date"],
                    "closed": bool(d["closed"]), "charges": charges, "owed": owed,
                    "paid": paid, "left": left,
                    "pct": 100.0 if owed <= 0 else max(0.0, min(100.0, paid / owed * 100))})
    return out


# ---------------------------------------------------------------- import
def seed_summary(path):
    """What a seed file holds, so you can tell old and new ones apart before importing."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    periods = data.get("periods", [])
    return {"periods": len(periods),
            "first": periods[0]["date"] if periods else None,
            "last": periods[-1]["date"] if periods else None,
            "opening": float(data.get("settings", {}).get("opening_savings", 0)),
            "total": (data.get("expected") or {}).get("total_savings")}


def reimport_seed(conn, path):
    """Start over from the spreadsheet: replace every pay period, paycheck, bill, payee, person
    and debt with what's in the seed file. Keeps the login password, linked banks, downloaded
    bank transactions (back to review) and the bank start date."""
    with open(path) as f:
        json.load(f)                                    # fail before deleting anything
    for t in ("payments", "paychecks", "other_income", "debt_charges", "debts", "periods",
              "bank_rules", "payees", "people"):
        conn.execute(f"DELETE FROM {t}")
    conn.execute("""UPDATE bank_txns SET status = 'new', action = NULL, period_id = NULL, payee_id = NULL,
                    person_id = NULL, payment_id = NULL, other_income_id = NULL, paycheck_id = NULL,
                    reviewed = NULL""")
    import_seed(conn, path)


def import_seed(conn, path):
    """Load the JSON exported from the Google Sheet into an empty database."""
    with open(path) as f:
        data = json.load(f)
    init_db(conn)
    for k, v in data.get("settings", {}).items():
        set_setting(conn, k, v)
    for name in data["people"]:
        conn.execute("INSERT OR IGNORE INTO people(name) VALUES (?)", (name,))
    for i, name in enumerate(data["payees"]):
        conn.execute("INSERT OR IGNORE INTO payees(name, sort) VALUES (?, ?)", (name, i))
    people = {r["name"]: r["id"] for r in conn.execute("SELECT * FROM people")}
    payees = {r["name"]: r["id"] for r in conn.execute("SELECT * FROM payees")}
    for p in data["periods"]:
        pid = conn.execute("INSERT INTO periods(date) VALUES (?)", (p["date"],)).lastrowid
        for c in p["paychecks"]:
            conn.execute("INSERT INTO paychecks(period_id, person_id, gross, transferred, retained) "
                         "VALUES (?, ?, ?, ?, ?)",
                         (pid, people[c["person"]], c["gross"], c["transferred"], c["retained"]))
        for o in p["other_income"]:
            conn.execute("INSERT INTO other_income(period_id, amount, note) VALUES (?, ?, ?)",
                         (pid, o["amount"], o.get("note", "")))
        for m in p["payments"]:
            conn.execute("INSERT INTO payments(period_id, payee_id, amount, note) VALUES (?, ?, ?, ?)",
                         (pid, payees[m["payee"]], m["amount"], m.get("note", "")))
    for d in data.get("debts", []):
        did = conn.execute("INSERT INTO debts(name, payee_id, start_date) VALUES (?, ?, ?)",
                           (d["name"], payees[d["payee"]], d["start_date"])).lastrowid
        for a in d["charges"]:
            conn.execute("INSERT INTO debt_charges(debt_id, amount) VALUES (?, ?)", (did, a))
    # Each person's default retain % = what their most recent paycheck used.
    for person in conn.execute("SELECT id FROM people").fetchall():
        last = conn.execute("""SELECT k.gross, k.retained FROM paychecks k JOIN periods p ON p.id = k.period_id
                               WHERE k.person_id = ? AND k.gross > 0 ORDER BY p.date DESC LIMIT 1""",
                            (person["id"],)).fetchone()
        if last:
            conn.execute("UPDATE people SET default_retain_pct = ? WHERE id = ?",
                         (round(last["retained"] / last["gross"] * 100, 2), person["id"]))
    # Payees with no payments in the last year start out hidden from the entry form.
    cutoff = (date.fromisoformat(data["periods"][-1]["date"]) - timedelta(days=365)).isoformat()
    conn.execute("""UPDATE payees SET active = 0 WHERE id NOT IN (
        SELECT m.payee_id FROM payments m JOIN periods p ON p.id = m.period_id WHERE p.date >= ?)""",
                 (cutoff,))
    conn.commit()
