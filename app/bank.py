"""Bank sync through Plaid: link / reconnect banks, download transactions, and a review
queue where each transaction becomes a bill payment, a paycheck, other income, or is
ignored. Nothing changes your pay periods until you approve it."""
import re
import threading
import time
from datetime import date, datetime, timedelta

from flask import (Blueprint, current_app, flash, jsonify, redirect, render_template, request,
                   url_for)

from .db import retain_pct_for, connect, get_db, get_setting, money, set_setting
from .plaid import WATCHED_SUBTYPES, WEAK_SECRETS, PlaidClient, PlaidError, decrypt, encrypt

bp = Blueprint("bank", __name__, url_prefix="/bank")
TRIAL_ITEM_LIMIT = 10


# ---------------------------------------------------------------- config / client
def plaid_configured(app=None):
    cfg = (app or current_app).config
    return bool(cfg.get("PLAID_CLIENT_ID") and cfg.get("PLAID_SECRET"))


def secret_key_ok(app=None):
    return (app or current_app).config["SECRET_KEY"] not in WEAK_SECRETS


def client(app=None):
    cfg = (app or current_app).config
    return PlaidClient(cfg["PLAID_CLIENT_ID"], cfg["PLAID_SECRET"], cfg.get("PLAID_ENV", "production"),
                       base_url=cfg.get("PLAID_BASE_URL"))


def _token(app, item):
    return decrypt(app.config["SECRET_KEY"], item["access_token_enc"])


# ---------------------------------------------------------------- pay periods
def period_for_date(conn, d, create=False):
    """The pay period a transaction belongs to: the last pay date on or before it.
    With create=True, pay periods are added (every N days) to cover dates past the last one."""
    row = conn.execute("SELECT id, date FROM periods WHERE date <= ? ORDER BY date DESC LIMIT 1",
                       (d,)).fetchone()
    if row is None:
        return None
    step = int(get_setting(conn, "pay_frequency_days") or 14)
    last = conn.execute("SELECT MAX(date) FROM periods").fetchone()[0]
    if create and row["date"] == last:
        nxt = date.fromisoformat(last) + timedelta(days=step)
        while nxt <= date.fromisoformat(d):
            pid = conn.execute("INSERT INTO periods(date) VALUES (?)", (nxt.isoformat(),)).lastrowid
            row = {"id": pid, "date": nxt.isoformat()}
            nxt += timedelta(days=step)
    return row


# ---------------------------------------------------------------- rules
def clean_name(name):
    """'ACH DEBIT COMCAST 8155 400 #12345' -> 'COMCAST' -ish: a sensible default rule pattern."""
    n = re.sub(r"[#*]?\d[\d\-/#*]*", " ", name.upper())
    n = re.sub(r"\b(ACH|DEBIT|CREDIT|PURCHASE|POS|WEB|PMT|PAYMENT|ONLINE|ELECTRONIC|WITHDRAWAL|"
               r"DEPOSIT|RECURRING|CARD|TRANSFER|PPD|ID|CO|ENTRY|DES|INDN|ORIG|BILL|PAY)\b", " ", n)
    n = re.sub(r"[^A-Z& ]", " ", n)
    words = [w for w in n.split() if len(w) > 1]
    return " ".join(words[:3]) or name.upper()[:20]


def match_rule(conn, txn):
    hay = f"{txn['name']} {txn['merchant']}".upper()
    rules = conn.execute("SELECT * FROM bank_rules ORDER BY length(pattern) DESC").fetchall()
    for r in rules:
        if r["pattern"].upper() in hay:
            return r
    return None


def suggest(conn, txn):
    """Best guess for a new transaction: a saved rule, else money in = income, out = bill."""
    r = match_rule(conn, txn)
    if r:
        return {"action": r["action"], "payee_id": r["payee_id"], "person_id": r["person_id"],
                "rule": r["pattern"]}
    if txn["amount"] < 0:
        return {"action": "other_income", "payee_id": None, "person_id": None, "rule": None}
    return {"action": "payee", "payee_id": guess_payee(conn, txn), "person_id": None, "rule": None}


def guess_payee(conn, txn):
    """No rule yet: pick a bill whose name appears in the description ('NICOR GAS' -> Nicor Gas)."""
    hay = " " + re.sub(r"[^a-z0-9]+", " ", f"{txn['name']} {txn['merchant']}".lower()) + " "
    best, best_len = None, 0
    for y in conn.execute("SELECT id, name, active FROM payees ORDER BY active DESC, sort"):
        words = [w for w in re.sub(r"[^a-z0-9]+", " ", y["name"].lower()).split()
                 if w not in {"the", "bill", "card", "company", "s"}]
        if not words:
            continue
        full = " " + " ".join(words) + " "
        if full in hay and len(full) > best_len:
            best, best_len = y["id"], len(full)
        elif len(words[0]) >= 4 and f" {words[0]} " in hay and len(words[0]) + 1 > best_len:
            best, best_len = y["id"], len(words[0]) + 1
    return best


# ---------------------------------------------------------------- sync
def watched(account):
    """Saverr watches checking and savings accounts; anything else starts out skipped."""
    return account.get("type") == "depository" and account.get("subtype") in WATCHED_SUBTYPES


def _store_accounts(conn, item_row_id, accounts):
    for a in accounts:
        bal = a.get("balances", {})
        conn.execute("""
            INSERT INTO bank_accounts(bank_item_id, account_id, name, mask, type, subtype,
                                      current_balance, available_balance, include)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET name = excluded.name, mask = excluded.mask,
              current_balance = excluded.current_balance, available_balance = excluded.available_balance""",
                     (item_row_id, a["account_id"], a.get("official_name") or a.get("name") or "Account",
                      a.get("mask") or "", a.get("type") or "", a.get("subtype") or "",
                      bal.get("current"), bal.get("available"), 1 if watched(a) else 0))


def sync_item(app, conn, item):
    """Pull everything new for one bank connection. Returns number of new transactions."""
    c = client(app)
    try:
        token = _token(app, item)
        cursor = item["cursor"]
        added, modified, removed = [], [], []
        start = cursor
        for _attempt in range(3):
            added, modified, removed, cursor = [], [], [], start
            try:
                while True:
                    r = c.sync(token, cursor)
                    added += r.get("added", [])
                    modified += r.get("modified", [])
                    removed += r.get("removed", [])
                    cursor = r["next_cursor"]
                    if not r.get("has_more"):
                        break
                break
            except PlaidError as e:
                if e.code != "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION":
                    raise
                time.sleep(1)
        accts = c.accounts(token)
        _store_accounts(conn, item["id"], accts.get("accounts", []))
        acct_ids = {r["account_id"]: r["id"] for r in conn.execute(
            "SELECT id, account_id FROM bank_accounts WHERE bank_item_id = ?", (item["id"],))}
        new = 0
        start = get_setting(conn, "bank_start_date") or ""
        for t in added + modified:
            if t.get("pending"):                 # wait until it posts; pending ones change
                continue
            aid = acct_ids.get(t["account_id"])
            if aid is None:
                continue
            exists = conn.execute("SELECT status FROM bank_txns WHERE transaction_id = ?",
                                  (t["transaction_id"],)).fetchone()
            vals = (t["date"], t.get("name") or "", t.get("merchant_name") or "", t["amount"])
            before = bool(start) and t["date"] < start   # already covered by your own records
            if exists is None:
                conn.execute("INSERT INTO bank_txns(transaction_id, account_id, date, name, merchant, amount, status) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (t["transaction_id"], aid, *vals, "skipped" if before else "new"))
                new += 0 if before else 1
            elif exists["status"] in ("new", "skipped"):
                conn.execute("UPDATE bank_txns SET date = ?, name = ?, merchant = ?, amount = ?, status = ? "
                             "WHERE transaction_id = ?",
                             (*vals, "skipped" if before else "new", t["transaction_id"]))
        for t in removed:
            conn.execute("DELETE FROM bank_txns WHERE transaction_id = ? AND status IN ('new', 'skipped')",
                         (t["transaction_id"],))
        conn.execute("UPDATE bank_items SET cursor = ?, status = 'ok', last_error = '', "
                     "last_synced = ? WHERE id = ?",
                     (cursor, datetime.now().isoformat(timespec="minutes"), item["id"]))
        conn.commit()
        return new
    except PlaidError as e:
        conn.rollback()
        status = "reconnect" if e.needs_reconnect else "error"
        conn.execute("UPDATE bank_items SET status = ?, last_error = ? WHERE id = ?",
                     (status, e.message or e.code, item["id"]))
        conn.commit()
        raise


def sync_all(app, conn):
    total, errors = 0, []
    for item in conn.execute("SELECT * FROM bank_items ORDER BY id").fetchall():
        try:
            total += sync_item(app, conn, item)
        except PlaidError as e:
            errors.append(f"{item['institution_name'] or 'Bank'}: {e.message or e.code}")
    set_setting(conn, "bank_last_sync", datetime.now().isoformat(timespec="minutes"))
    conn.commit()
    return total, errors


def start_scheduler(app):
    """Sync every BANK_SYNC_HOURS hours in a background thread (one per container)."""
    hours = float(app.config.get("BANK_SYNC_HOURS") or 0)
    if hours <= 0:
        return

    def loop():
        time.sleep(30)
        while True:
            if plaid_configured(app) and secret_key_ok(app):
                conn = connect(app.config["DATABASE"])
                try:
                    last = get_setting(conn, "bank_last_sync")
                    due = not last or datetime.fromisoformat(last) <= datetime.now() - timedelta(hours=hours)
                    if due and conn.execute("SELECT 1 FROM bank_items").fetchone():
                        n, errs = sync_all(app, conn)
                        app.logger.info("Bank sync: %d new transactions%s", n,
                                        f"; problems: {errs}" if errs else "")
                except Exception:
                    app.logger.exception("Bank sync failed")
                finally:
                    conn.close()
            time.sleep(600)

    threading.Thread(target=loop, name="bank-sync", daemon=True).start()


# ---------------------------------------------------------------- applying a reviewed transaction
def apply_txn(conn, txn, action, period_id, payee_id=None, person_id=None):
    """Turn a bank transaction into a Saverr entry. Returns an error string or None."""
    label = (txn["merchant"] or txn["name"])[:60]
    out = money(txn["amount"])                       # positive = money out
    ids = {"payment_id": None, "other_income_id": None, "paycheck_id": None, "applied_transferred": None}
    if action == "ignore":
        conn.execute("UPDATE bank_txns SET status = 'ignored', action = 'ignore', reviewed = ? "
                     "WHERE id = ?", (datetime.now().isoformat(timespec="minutes"), txn["id"]))
        return None
    if not period_id:
        return "pick a pay period"
    if action == "payee":
        if not payee_id:
            return "pick which bill it is"
        ids["payment_id"] = conn.execute(
            "INSERT INTO payments(period_id, payee_id, amount, note) VALUES (?, ?, ?, ?)",
            (period_id, payee_id, out, f"Bank: {label}")).lastrowid
    elif action == "other_income":
        ids["other_income_id"] = conn.execute(
            "INSERT INTO other_income(period_id, amount, note) VALUES (?, ?, ?)",
            (period_id, -out, f"Bank: {label}")).lastrowid
    elif action == "paycheck":
        if not person_id:
            return "pick whose paycheck it is"
        pay = -out
        person = conn.execute("SELECT * FROM people WHERE id = ?", (person_id,)).fetchone()
        existing = conn.execute("SELECT * FROM paychecks WHERE period_id = ? AND person_id = ?",
                                (period_id, person_id)).fetchone()
        if existing:   # a second deposit in the same period: add it, keep the same retain %
            ratio = existing["transferred"] / existing["gross"] if existing["gross"] else 1
            added = money(pay * ratio)
            conn.execute("UPDATE paychecks SET gross = gross + ?, transferred = transferred + ?, "
                         "retained = retained + ? WHERE id = ?",
                         (pay, added, pay - added, existing["id"]))
            ids["paycheck_id"] = existing["id"]
        else:
            on_date = conn.execute("SELECT date FROM periods WHERE id = ?", (period_id,)).fetchone()[0]
            pct = retain_pct_for(conn, person_id, on_date)
            added = money(pay - pay * pct / 100)
            ids["paycheck_id"] = conn.execute(
                "INSERT INTO paychecks(period_id, person_id, gross, transferred, retained) "
                "VALUES (?, ?, ?, ?, ?)",
                (period_id, person_id, pay, added, money(pay - added))).lastrowid
        ids["applied_transferred"] = added
    else:
        return "unknown action"
    conn.execute("""UPDATE bank_txns SET status = 'approved', action = ?, period_id = ?, payee_id = ?,
                    person_id = ?, payment_id = ?, other_income_id = ?, paycheck_id = ?, reviewed = ?,
                    applied_transferred = ? WHERE id = ?""",
                 (action, period_id, payee_id, person_id, ids["payment_id"], ids["other_income_id"],
                  ids["paycheck_id"], datetime.now().isoformat(timespec="minutes"),
                  ids["applied_transferred"], txn["id"]))
    return None


def undo_txn(conn, txn):
    """Take a reviewed transaction back out of its pay period and return it to the queue."""
    out = money(txn["amount"])
    if txn["action"] == "payee":
        row = conn.execute("SELECT id FROM payments WHERE id = ? OR (period_id = ? AND payee_id = ? "
                           "AND abs(amount - ?) < 0.005) ORDER BY id = ? DESC LIMIT 1",
                           (txn["payment_id"], txn["period_id"], txn["payee_id"], out,
                            txn["payment_id"])).fetchone()
        if row:
            conn.execute("DELETE FROM payments WHERE id = ?", (row["id"],))
    elif txn["action"] == "other_income":
        row = conn.execute("SELECT id FROM other_income WHERE id = ? OR (period_id = ? AND "
                           "abs(amount - ?) < 0.005) ORDER BY id = ? DESC LIMIT 1",
                           (txn["other_income_id"], txn["period_id"], -out,
                            txn["other_income_id"])).fetchone()
        if row:
            conn.execute("DELETE FROM other_income WHERE id = ?", (row["id"],))
    elif txn["action"] == "paycheck":
        pc = conn.execute("SELECT * FROM paychecks WHERE period_id = ? AND person_id = ?",
                          (txn["period_id"], txn["person_id"])).fetchone()
        if pc:
            pay = -out
            if txn["applied_transferred"] is not None:       # exactly what was added
                tr_add = txn["applied_transferred"]
            else:                                            # approved by an older version
                tr_add = money(pay * (pc["transferred"] / pc["gross"] if pc["gross"] else 1))
            gross = pc["gross"] - pay
            if gross <= 0.005:
                conn.execute("DELETE FROM paychecks WHERE id = ?", (pc["id"],))
            else:
                conn.execute("UPDATE paychecks SET gross = ?, transferred = transferred - ?, "
                             "retained = retained - ? WHERE id = ?",
                             (gross, tr_add, pay - tr_add, pc["id"]))
    conn.execute("""UPDATE bank_txns SET status = 'new', action = NULL, period_id = NULL, payee_id = NULL,
                    person_id = NULL, payment_id = NULL, other_income_id = NULL, paycheck_id = NULL,
                    reviewed = NULL, applied_transferred = NULL WHERE id = ?""", (txn["id"],))


def apply_start_date(conn, start):
    """Bank transactions before `start` are already in your own records: take back out any
    that were approved, and set them all aside. Ones on or after it go back to review."""
    undone = skipped = restored = 0
    for t in conn.execute("SELECT * FROM bank_txns WHERE date < ? AND status != 'skipped'", (start,)).fetchall():
        if t["status"] == "approved":
            undo_txn(conn, t)
            undone += 1
        conn.execute("UPDATE bank_txns SET status = 'skipped', action = NULL, period_id = NULL, payee_id = NULL, "
                     "person_id = NULL, payment_id = NULL, other_income_id = NULL, paycheck_id = NULL, "
                     "reviewed = NULL WHERE id = ?", (t["id"],))
        skipped += 1
    restored = conn.execute("UPDATE bank_txns SET status = 'new' WHERE date >= ? AND status = 'skipped'",
                            (start,)).rowcount
    set_setting(conn, "bank_start_date", start)
    return undone, skipped, restored


def default_start_date(conn):
    """The day your own records stop: the next pay date after the last pay period."""
    from .db import next_period_date
    return next_period_date(conn)


# ---------------------------------------------------------------- pages
def _guard_json():
    if not plaid_configured():
        return jsonify(error="Plaid isn't set up. Add PLAID_CLIENT_ID and PLAID_SECRET."), 400
    if not secret_key_ok():
        return jsonify(error="Set a real SECRET_KEY in your compose file before linking a bank."), 400
    return None


@bp.route("/")
def index():
    conn = get_db()
    items = conn.execute("SELECT * FROM bank_items ORDER BY id").fetchall()
    accounts = conn.execute("SELECT * FROM bank_accounts ORDER BY bank_item_id, type, name").fetchall()
    pending = conn.execute("SELECT COUNT(*) FROM bank_txns t JOIN bank_accounts a ON a.id = t.account_id "
                           "WHERE t.status = 'new' AND a.include = 1").fetchone()[0]
    rules = conn.execute("""SELECT r.*, y.name AS payee, p.name AS person FROM bank_rules r
                            LEFT JOIN payees y ON y.id = r.payee_id LEFT JOIN people p ON p.id = r.person_id
                            ORDER BY r.pattern""").fetchall()
    return render_template("bank.html", configured=plaid_configured(), key_ok=secret_key_ok(),
                           env=current_app.config.get("PLAID_ENV", "production"),
                           items=items, accounts=accounts, pending=pending, rules=rules,
                           last_sync=get_setting(conn, "bank_last_sync"),
                           slots_used=int(get_setting(conn, "plaid_items_created") or 0),
                           limit=TRIAL_ITEM_LIMIT,
                           sync_hours=current_app.config.get("BANK_SYNC_HOURS"),
                           start_date=get_setting(conn, "bank_start_date") or "",
                           suggested_start=default_start_date(conn),
                           skipped=conn.execute("SELECT COUNT(*) FROM bank_txns WHERE status = 'skipped'").fetchone()[0],
                           approved_before=conn.execute(
                               "SELECT COUNT(*) FROM bank_txns WHERE status = 'approved' AND date < ?",
                               (default_start_date(conn),)).fetchone()[0])


@bp.route("/link-token", methods=["POST"])
def link_token():
    bad = _guard_json()
    if bad:
        return bad
    conn = get_db()
    item_id = request.json.get("item") if request.is_json else None
    try:
        if item_id:
            item = conn.execute("SELECT * FROM bank_items WHERE id = ?", (item_id,)).fetchone()
            return jsonify(link_token=client().link_token(access_token=_token(current_app, item)))
        return jsonify(link_token=client().link_token())
    except PlaidError as e:
        return jsonify(error=e.message or e.code), 400


@bp.route("/exchange", methods=["POST"])
def exchange():
    bad = _guard_json()
    if bad:
        return bad
    conn = get_db()
    data = request.get_json(force=True)
    inst = (data.get("metadata") or {}).get("institution") or {}
    try:
        token, item_id = client().exchange(data["public_token"])
    except (PlaidError, KeyError) as e:
        return jsonify(error=getattr(e, "message", None) or "Couldn't finish linking."), 400
    conn.execute("INSERT INTO bank_items(item_id, access_token_enc, institution_id, institution_name) "
                 "VALUES (?, ?, ?, ?)",
                 (item_id, encrypt(current_app.config["SECRET_KEY"], token),
                  inst.get("institution_id", ""), inst.get("name", "")))
    set_setting(conn, "plaid_items_created", int(get_setting(conn, "plaid_items_created") or 0) + 1)
    if not get_setting(conn, "bank_start_date") and conn.execute("SELECT 1 FROM periods").fetchone():
        set_setting(conn, "bank_start_date", default_start_date(conn))
    conn.commit()
    item = conn.execute("SELECT * FROM bank_items WHERE item_id = ?", (item_id,)).fetchone()
    try:
        n = sync_item(current_app, conn, item)
        msg = f"Linked {inst.get('name') or 'your bank'}. {n} transactions downloaded."
    except PlaidError as e:
        msg = (f"Linked {inst.get('name') or 'your bank'}. Transactions aren't ready yet "
               f"({e.message or e.code}); Saverr will try again automatically.")
    flash(msg, "ok")
    return jsonify(ok=True)


@bp.route("/reconnected/<int:iid>", methods=["POST"])
def reconnected(iid):
    conn = get_db()
    conn.execute("UPDATE bank_items SET status = 'ok', last_error = '' WHERE id = ?", (iid,))
    conn.commit()
    item = conn.execute("SELECT * FROM bank_items WHERE id = ?", (iid,)).fetchone()
    try:
        n = sync_item(current_app, conn, item)
        flash(f"Reconnected. {n} new transactions.", "ok")
    except PlaidError as e:
        flash(f"Reconnected, but syncing failed: {e.message or e.code}", "error")
    return jsonify(ok=True)


@bp.route("/sync", methods=["POST"])
def sync_now():
    conn = get_db()
    if not (plaid_configured() and secret_key_ok()):
        flash("Plaid isn't set up yet.", "error")
        return redirect(url_for("bank.index"))
    n, errors = sync_all(current_app, conn)
    flash(f"Synced. {n} new transactions." + ("" if not errors else " Problems: " + "; ".join(errors)),
          "error" if errors else "ok")
    return redirect(request.form.get("next") or url_for("bank.index"))


@bp.route("/items/<int:iid>/remove", methods=["POST"])
def remove_item(iid):
    conn = get_db()
    item = conn.execute("SELECT * FROM bank_items WHERE id = ?", (iid,)).fetchone()
    if item:
        try:
            client().remove(_token(current_app, item))
        except PlaidError as e:
            current_app.logger.warning("Plaid item remove failed: %s", e)
        conn.execute("DELETE FROM bank_txns WHERE status = 'new' AND account_id IN "
                     "(SELECT id FROM bank_accounts WHERE bank_item_id = ?)", (iid,))
        conn.execute("DELETE FROM bank_items WHERE id = ?", (iid,))
        conn.commit()
        flash(f"Disconnected {item['institution_name'] or 'bank'}. Entries you already approved stay "
              "in your pay periods.", "ok")
    return redirect(url_for("bank.index"))


@bp.route("/start-date", methods=["POST"])
def set_start_date():
    conn = get_db()
    start = request.form.get("start_date", "")
    try:
        date.fromisoformat(start)
    except ValueError:
        flash("Pick a valid date.", "error")
        return redirect(url_for("bank.index"))
    undone, skipped, restored = apply_start_date(conn, start)
    conn.commit()
    parts = [f"Tracking bank transactions from {date.fromisoformat(start).strftime('%b %-d, %Y')}."]
    if undone:
        parts.append(f"Took {undone} earlier approved transaction{'s' if undone != 1 else ''} back out of your pay periods.")
    if skipped:
        parts.append(f"Set aside {skipped} earlier transaction{'s' if skipped != 1 else ''}.")
    if restored:
        parts.append(f"{restored} transaction{'s' if restored != 1 else ''} moved back to review.")
    flash(" ".join(parts), "ok")
    return redirect(url_for("bank.index"))


@bp.route("/accounts/<int:aid>/toggle", methods=["POST"])
def toggle_account(aid):
    conn = get_db()
    conn.execute("UPDATE bank_accounts SET include = 1 - include WHERE id = ?", (aid,))
    conn.commit()
    return redirect(url_for("bank.index"))


@bp.route("/rules/<int:rid>/delete", methods=["POST"])
def delete_rule(rid):
    conn = get_db()
    conn.execute("DELETE FROM bank_rules WHERE id = ?", (rid,))
    conn.commit()
    return redirect(url_for("bank.index") + "#rules")


@bp.route("/review", methods=["GET", "POST"])
def review():
    conn = get_db()
    if request.method == "POST":
        f = request.form
        done, problems = 0, []
        ids = [int(x) for x in f.getlist("txn")]
        only = f.get("only")
        if only:
            ids = [int(only)]
        for tid in ids:
            if not only and not f.get(f"ok_{tid}"):
                continue
            txn = conn.execute("SELECT * FROM bank_txns WHERE id = ? AND status = 'new'", (tid,)).fetchone()
            if not txn:
                continue
            action = f.get(f"action_{tid}", "")
            target = f.get(f"target_{tid}", "")
            payee_id = int(target) if action == "payee" and target.isdigit() else None
            person_id = int(target) if action == "paycheck" and target.isdigit() else None
            pid = f.get(f"period_{tid}", "")
            if pid == "auto":
                p = period_for_date(conn, txn["date"], create=True)
                pid = p["id"] if p else None
            pid = int(pid) if pid else None
            err = apply_txn(conn, txn, action, pid, payee_id, person_id)
            if err:
                problems.append(f"{txn['date']} {txn['name'][:30]}: {err}")
                continue
            done += 1
            pattern = f.get(f"rule_{tid}", "").strip().upper()
            if f.get(f"remember_{tid}") and pattern:
                conn.execute("""INSERT INTO bank_rules(pattern, action, payee_id, person_id) VALUES (?, ?, ?, ?)
                                ON CONFLICT(pattern) DO UPDATE SET action = excluded.action,
                                payee_id = excluded.payee_id, person_id = excluded.person_id""",
                             (pattern, action, payee_id, person_id))
        conn.commit()
        if done:
            flash(f"Saved {done} transaction{'s' if done != 1 else ''}.", "ok")
        for p in problems:
            flash(p, "error")
        return redirect(url_for("bank.review"))

    txns = conn.execute("""SELECT t.*, a.name AS account, a.mask FROM bank_txns t
                           JOIN bank_accounts a ON a.id = t.account_id
                           WHERE t.status = 'new' AND a.include = 1
                           ORDER BY t.date DESC, t.id DESC LIMIT 300""").fetchall()
    periods = conn.execute("SELECT id, date FROM periods ORDER BY date DESC LIMIT 60").fetchall()
    rows = []
    for t in txns:
        s = suggest(conn, t)
        p = period_for_date(conn, t["date"])
        last = periods[0]["date"] if periods else None
        step = int(get_setting(conn, "pay_frequency_days") or 14)
        beyond = last and t["date"] >= (date.fromisoformat(last) + timedelta(days=step)).isoformat()
        rows.append({"t": t, "s": s, "period_id": "auto" if beyond else (p["id"] if p else ""),
                     "pattern": s["rule"] or clean_name(t["merchant"] or t["name"]),
                     "ready": bool(s["rule"])})
    recent = conn.execute("""SELECT t.*, y.name AS payee, pe.name AS person, p.date AS period_date
                             FROM bank_txns t LEFT JOIN payees y ON y.id = t.payee_id
                             LEFT JOIN people pe ON pe.id = t.person_id LEFT JOIN periods p ON p.id = t.period_id
                             WHERE t.status IN ('approved', 'ignored')
                             ORDER BY t.reviewed DESC, t.id DESC LIMIT 25""").fetchall()
    return render_template("bank_review.html", rows=rows, periods=periods, recent=recent,
                           payees=conn.execute("SELECT * FROM payees ORDER BY active DESC, sort, name").fetchall(),
                           people=conn.execute("SELECT * FROM people ORDER BY id").fetchall())


@bp.route("/review/<int:tid>/undo", methods=["POST"])
def undo(tid):
    conn = get_db()
    txn = conn.execute("SELECT * FROM bank_txns WHERE id = ? AND status != 'new'", (tid,)).fetchone()
    if txn:
        undo_txn(conn, txn)
        conn.commit()
        flash("Moved back to the review list.", "ok")
    return redirect(url_for("bank.review"))


@bp.app_context_processor
def inject_bank_count():
    try:
        n = get_db().execute("SELECT COUNT(*) FROM bank_txns t JOIN bank_accounts a ON a.id = t.account_id "
                             "WHERE t.status = 'new' AND a.include = 1").fetchone()[0]
    except Exception:
        n = 0
    return {"bank_to_review": n, "bank_enabled": plaid_configured()}
