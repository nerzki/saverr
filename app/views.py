import csv
import io
import hmac
import time
from collections import defaultdict
from datetime import date
from functools import wraps

from werkzeug.security import check_password_hash, generate_password_hash

from flask import (Blueprint, Response, current_app, flash, redirect, render_template,
                   request, session, url_for)

from . import security as sec
from .db import (reimport_seed, seed_summary, retain_pct_for, debt_rows, get_db, get_setting, money, month_key, month_label,
                 monthly_rows, next_period_date, parse_amounts, period_rows, set_setting,
                 total_savings)

bp = Blueprint("main", __name__)


def register_filters(app):
    @app.template_filter("usd")
    def usd(v):
        v = float(v or 0)
        return ("-$" if v < 0 else "$") + f"{abs(v):,.2f}"

    @app.template_filter("nicedate")
    def nicedate(iso):
        d = date.fromisoformat(iso)
        return d.strftime("%b %-d, %Y")

    @app.template_filter("sheetdate")
    def sheetdate(iso):
        d = date.fromisoformat(iso)
        return d.strftime("%b-") + str(d.day) + d.strftime("-%Y")   # Jun-22-2018, like the sheet

    @app.template_filter("amounts")
    def amounts(values):
        return "+".join(f"{v:g}" if v != int(v) else f"{v:.0f}" for v in values)


# ---------------------------------------------------------------- auth
# The password set in the app (stored hashed in the database) wins. Until one is set,
# the APP_PASSWORD from docker-compose is used. Changing it logs out every other browser.
def _stored_hash(conn):
    return get_setting(conn, "password_hash") or ""


def login_enabled(conn):
    return bool(_stored_hash(conn) or current_app.config["APP_PASSWORD"])


def password_ok(conn, given):
    h = _stored_hash(conn)
    if h:
        return check_password_hash(h, given)
    env = current_app.config["APP_PASSWORD"]
    return bool(env) and hmac.compare_digest(given.encode(), env.encode())


def _pw_version(conn):
    return get_setting(conn, "password_version") or "0"


# ---- read-only guest login (e.g. for Mommy): its own password, set in Settings
def _guest_hash(conn):
    return get_setting(conn, "guest_password_hash") or ""


def _guest_version(conn):
    return "g" + (get_setting(conn, "guest_password_version") or "0")


def is_guest():
    return session.get("role") == "guest"


# Pages a guest may open (all GET only). Everything else is for the full login.
GUEST_PAGES = {"main.dashboard", "main.periods", "main.period_edit", "main.debts", "main.reports",
               "main.export_csv", "main.export_payments_csv", "main.logout",
               "sheet.view", "sheet.download"}


@bp.app_context_processor
def inject_login_state():
    try:
        enabled = login_enabled(get_db())
    except Exception:
        enabled = bool(current_app.config["APP_PASSWORD"])
    return {"login_enabled": enabled, "readonly": enabled and is_guest()}


@bp.after_app_request
def security_headers(resp):
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


@bp.before_app_request
def require_login():
    if request.endpoint in ("main.login", "main.login_code", "static"):
        return None
    conn = get_db()
    if not login_enabled(conn):
        return None
    role = "guest" if is_guest() else "admin"
    if session.get("ok") and session.get("tf_ver") != sec.twofa_version(conn, role):
        session.clear()               # two-step login was turned on/off/reset since this login
    if session.get("ok"):
        if is_guest():
            if _guest_hash(conn) and session.get("pw_ver") == _guest_version(conn):
                if request.method == "GET" and request.endpoint in GUEST_PAGES:
                    return None
                flash("Guest access is view-only.", "error")
                return redirect(url_for("main.dashboard"))
        elif session.get("pw_ver") == _pw_version(conn):
            return None
    pending = session.get("pending")           # keep a login that's waiting for its code
    session.clear()
    if pending:
        session["pending"] = pending
    return redirect(url_for("main.login", next=request.path))


def _finish_login(conn, role, ver):
    sec.record_attempt(conn, True)
    session.clear()
    session["ok"] = True
    session["role"] = role
    session["pw_ver"] = ver
    session["tf_ver"] = sec.twofa_version(conn, role)
    session.permanent = True


def _next_url():
    nxt = request.args.get("next", "/")
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else "/"


@bp.route("/login", methods=["GET", "POST"])
def login():
    conn = get_db()
    if request.method == "POST":
        wait = sec.locked_for(conn)
        if wait:
            flash(f"Too many wrong tries. Try again in {sec.wait_text(wait)}.", "error")
            return render_template("login.html"), 429
        given = request.form.get("password", "")
        role = None
        if password_ok(conn, given):
            role, ver = "admin", _pw_version(conn)
        elif _guest_hash(conn) and login_enabled(conn) and check_password_hash(_guest_hash(conn), given):
            role, ver = "guest", _guest_version(conn)
        if role:
            if sec.twofa_enabled(conn, role) and not sec.device_trusted(conn, role):
                session.clear()
                session["pending"] = {"role": role, "ver": ver, "t": int(time.time())}
                return redirect(url_for("main.login_code", next=_next_url()))
            _finish_login(conn, role, ver)
            return redirect(_next_url())
        sec.record_attempt(conn, False)
        wait = sec.locked_for(conn)
        flash(f"Wrong password. Too many wrong tries: try again in {sec.wait_text(wait)}." if wait
              else "Wrong password.", "error")
    return render_template("login.html")


@bp.route("/login/code", methods=["GET", "POST"])
def login_code():
    conn = get_db()
    p = session.get("pending")
    if not p or time.time() - p.get("t", 0) > 300:
        session.pop("pending", None)
        return redirect(url_for("main.login", next=_next_url()))
    if request.method == "POST":
        wait = sec.locked_for(conn)
        if wait:
            flash(f"Too many wrong tries. Try again in {sec.wait_text(wait)}.", "error")
            return render_template("login_code.html"), 429
        how = sec.verify_second_factor(conn, p["role"], request.form.get("code", ""))
        if how:
            role, ver = p["role"], p["ver"]
            _finish_login(conn, role, ver)
            conn.commit()
            if how == "recovery":
                flash(f"Recovery code used. {sec.recovery_left(conn, role)} left. Set up two-step login "
                      "again in Settings if you've lost your phone.", "error")
            resp = redirect(_next_url())
            if request.form.get("remember"):
                resp.set_cookie(f"{sec.TRUST_COOKIE}_{role}", sec.trust_token(conn, role),
                                max_age=sec.TRUST_DAYS * 86400, httponly=True, samesite="Lax",
                                secure=request.is_secure)
            return resp
        sec.record_attempt(conn, False)
        wait = sec.locked_for(conn)
        if wait:
            session.pop("pending", None)
            flash(f"Too many wrong tries. Try again in {sec.wait_text(wait)}.", "error")
            return redirect(url_for("main.login"))
        flash("That code didn't work. Check your authenticator app and try again.", "error")
    return render_template("login_code.html")


@bp.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("main.login"))


@bp.route("/settings/start-over", methods=["POST"])
def start_over():
    conn = get_db()
    path = current_app.config["SEED_FILE"] or ""
    if request.form.get("confirm", "").strip().upper() != "START OVER":
        flash('Type START OVER to confirm.', "error")
    elif not seed_summary(path):
        flash("No seed file found. Put seed_data.json in your seed folder first.", "error")
    else:
        reimport_seed(conn, path)
        from .bank import apply_start_date, default_start_date
        start = get_setting(conn, "bank_start_date")
        if not start and conn.execute("SELECT 1 FROM bank_txns").fetchone():
            start = default_start_date(conn)        # don't let old bank transactions double up
        note = ""
        if start:
            _, skipped, _ = apply_start_date(conn, start)
            waiting = conn.execute("SELECT COUNT(*) FROM bank_txns WHERE status = 'new'").fetchone()[0]
            note = (f" Bank transactions before {date.fromisoformat(start).strftime('%b %-d, %Y')} were set aside"
                    f" ({skipped}); {waiting} newer one{'s are' if waiting != 1 else ' is'} waiting for review.")
        conn.commit()
        flash(f"Started over from your spreadsheet. Total savings: ${total_savings(conn):,.2f}." + note, "ok")
        return redirect(url_for("main.dashboard"))
    return redirect(url_for("main.settings") + "#start-over")


@bp.route("/settings/guest", methods=["POST"])
def guest_password():
    conn = get_db()
    f = request.form
    if f.get("action") == "off":
        set_setting(conn, "guest_password_hash", "")
        set_setting(conn, "guest_password_version", int(get_setting(conn, "guest_password_version") or 0) + 1)
        conn.commit()
        flash("Guest access turned off. Anyone using it has been logged out.", "ok")
    else:
        new, confirm = f.get("guest_password", ""), f.get("guest_confirm", "")
        if not login_enabled(conn):
            flash("Set your own password first.", "error")
        elif len(new) < 12:
            flash("Guest password must be at least 12 characters.", "error")
        elif new != confirm:
            flash("The guest passwords don't match.", "error")
        elif password_ok(conn, new):
            flash("Use a different password from your own.", "error")
        else:
            set_setting(conn, "guest_password_hash", generate_password_hash(new))
            set_setting(conn, "guest_password_version", int(get_setting(conn, "guest_password_version") or 0) + 1)
            conn.commit()
            flash("Guest password saved. Anyone logged in as guest before needs the new one.", "ok")
    return redirect(url_for("main.settings") + "#guest")


# ---------------------------------------------------------------- two-step login setup
def _role_arg():
    role = request.values.get("role", "admin")
    return role if role in ("admin", "guest") else "admin"


@bp.route("/settings/2fa/setup", methods=["GET", "POST"])
def twofa_setup():
    conn = get_db()
    role = _role_arg()
    if role == "guest" and not _guest_hash(conn):
        flash("Turn on guest access first.", "error")
        return redirect(url_for("main.settings") + "#twofa")
    if not login_enabled(conn):
        flash("Set your own password first.", "error")
        return redirect(url_for("main.settings") + "#password")
    pending = session.get("tf_setup") or {}
    if request.method == "GET" or role not in pending:
        pending[role] = sec.new_secret()
        session["tf_setup"] = pending
    secret = pending[role]
    if request.method == "POST":
        if sec.totp_check(secret, request.form.get("code", "")) is not None:
            codes = sec.enable_twofa(conn, role, secret)
            set_setting(conn, f"twofa_{role}_last", sec.totp_check(secret, request.form["code"]))
            conn.commit()
            session.pop("tf_setup", None)
            if role == "admin":
                session["tf_ver"] = sec.twofa_version(conn, "admin")   # stay logged in here
            return render_template("twofa_codes.html", role=role, codes=codes)
        flash("That code didn't match. Make sure the phone's clock is right and try the newest code.", "error")
    account = "Guest" if role == "guest" else "Owner"
    uri = sec.otpauth_uri(secret, account)
    return render_template("twofa_setup.html", role=role, qr=sec.qr_svg(uri), key=sec.spaced(secret), uri=uri)


@bp.route("/settings/2fa/off", methods=["POST"])
def twofa_off():
    conn = get_db()
    role = _role_arg()
    if role == "admin" and not password_ok(conn, request.form.get("password", "")):
        flash("Enter your password to turn off two-step login.", "error")
        return redirect(url_for("main.settings") + "#twofa")
    sec.disable_twofa(conn, role)
    conn.commit()
    if role == "admin":
        session["tf_ver"] = sec.twofa_version(conn, "admin")
    flash(("Two-step login turned off for " + ("the guest login." if role == "guest" else "your login.")), "ok")
    return redirect(url_for("main.settings") + "#twofa")


@bp.route("/settings/password", methods=["POST"])
def change_password():
    conn = get_db()
    f = request.form
    new, confirm = f.get("new_password", ""), f.get("confirm_password", "")
    if login_enabled(conn) and not password_ok(conn, f.get("current_password", "")):
        flash("Current password is wrong.", "error")
    elif len(new) < 12:
        flash("New password must be at least 12 characters.", "error")
    elif new != confirm:
        flash("The new passwords don't match.", "error")
    else:
        set_setting(conn, "password_hash", generate_password_hash(new))
        ver = str(int(_pw_version(conn)) + 1)
        set_setting(conn, "password_version", ver)
        conn.commit()
        session.clear()
        session["ok"] = True
        session["role"] = "admin"
        session["pw_ver"] = ver
        session["tf_ver"] = sec.twofa_version(conn, "admin")
        session.permanent = True
        flash("Password changed. Other browsers and phones will need to log in again.", "ok")
    return redirect(url_for("main.settings") + "#password")


# ---------------------------------------------------------------- dashboard
def bar_chart(months, width=1100, height=260):
    """Pre-compute bar geometry so the template only draws rectangles."""
    if not months:
        return None
    vals = [m["savings"] for m in months]
    top, bottom = max(max(vals), 0), min(min(vals), 0)
    span = (top - bottom) or 1
    pad_l, pad_b, pad_t = 84, 28, 12
    plot_h = height - pad_b - pad_t
    zero_y = pad_t + top / span * plot_h
    slot = (width - pad_l) / len(months)
    bars = []
    for i, m in enumerate(months):
        h = abs(m["savings"]) / span * plot_h
        y = zero_y - h if m["savings"] >= 0 else zero_y
        bars.append({"x": pad_l + i * slot + slot * 0.15, "y": y, "w": slot * 0.7, "h": max(h, 1),
                     "neg": m["savings"] < 0, "label": m["label"], "value": m["savings"],
                     "tick": i % max(1, len(months) // 8) == 0, "cx": pad_l + i * slot + slot / 2})
    return {"w": width, "h": height, "zero_y": zero_y, "pad_l": pad_l, "bars": bars,
            "top": top, "bottom": bottom, "base": height - 6}


@bp.route("/")
def dashboard():
    conn = get_db()
    periods = period_rows(conn)
    months = monthly_rows(periods)
    debts = [d for d in debt_rows(conn) if not d["closed"]]
    this_year = str(date.today().year)
    year_months = [m for m in months if m["key"].startswith(this_year)]
    return render_template(
        "dashboard.html",
        total=total_savings(conn, periods),
        last=periods[-1] if periods else None,
        recent=list(reversed(periods[-6:])),
        month=months[-1] if months else None,
        ytd=money(sum(m["savings"] for m in year_months)), year=this_year,
        debt_left=money(sum(d["left"] for d in debts)), debts=debts,
        chart=bar_chart(months[-24:]))


# ---------------------------------------------------------------- periods (ledger)
@bp.route("/periods")
def periods():
    conn = get_db()
    rows = period_rows(conn)
    years = sorted({r["date"][:4] for r in rows}, reverse=True)
    year = request.args.get("year", years[0] if years else "")
    shown = [r for r in rows if r["date"].startswith(year)] if year != "all" else rows
    months = {m["key"]: m for m in monthly_rows(rows)}
    groups = defaultdict(list)
    for r in shown:
        groups[month_key(r["date"])].insert(0, r)  # newest first
    ordered = [(k, month_label(k), groups[k], months.get(k)) for k in sorted(groups, reverse=True)]
    return render_template("periods.html", groups=ordered, years=years, year=year,
                           total=total_savings(conn, rows),
                           start=get_setting(conn, "savings_start_date"))


@bp.route("/periods/new", methods=["GET", "POST"])
def period_new():
    conn = get_db()
    if request.method == "POST":
        d = request.form.get("date", "")
        try:
            date.fromisoformat(d)
        except ValueError:
            flash("Enter a valid date.", "error")
            return redirect(url_for("main.period_new"))
        if conn.execute("SELECT 1 FROM periods WHERE date = ?", (d,)).fetchone():
            flash("That pay date already exists.", "error")
            return redirect(url_for("main.period_new"))
        pid = conn.execute("INSERT INTO periods(date) VALUES (?)", (d,)).lastrowid
        conn.commit()
        return redirect(url_for("main.period_edit", pid=pid))
    return render_template("period_new.html", suggested=next_period_date(conn))


def _period_or_404(conn, pid):
    p = conn.execute("SELECT * FROM periods WHERE id = ?", (pid,)).fetchone()
    if p is None:
        from flask import abort
        abort(404)
    return p


@bp.route("/periods/<int:pid>", methods=["GET", "POST"])
def period_edit(pid):
    conn = get_db()
    period = _period_or_404(conn, pid)
    people = conn.execute("SELECT * FROM people ORDER BY id").fetchall()

    if request.method == "POST":
        errors = []
        f = request.form
        try:
            new_date = f.get("date", period["date"])
            date.fromisoformat(new_date)
        except ValueError:
            errors.append("Pay date is not a valid date.")
        # Paychecks: pay + retain %, or an explicit transferred amount. With a QIP bonus,
        # pay = net pay - net QIP, where net QIP = gross QIP x QIP % (Settings, default 70).
        qip_pct = float(get_setting(conn, "qip_net_pct") or 70)
        checks = []
        for person in people:
            pre = f"pc{person['id']}_"
            gross_s = f.get(pre + "gross", "").strip()
            net_s = f.get(pre + "net", "").strip()
            qip_s = f.get(pre + "qip", "").strip()
            if not (gross_s or net_s):
                continue
            try:
                net_pay = qip_gross = qip_net = None
                if qip_s:
                    qip_gross = parse_amounts(qip_s)[0]
                    qip_net = money(qip_gross * qip_pct / 100)
                if net_s and qip_net is not None:
                    net_pay = parse_amounts(net_s)[0]
                    gross = money(net_pay - qip_net)
                else:
                    gross = parse_amounts(gross_s or net_s)[0]
                    if qip_net is not None:
                        net_pay = money(gross + qip_net)
                if gross <= 0:
                    errors.append(f"{person['name']}'s pay after taking out the QIP isn't above zero.")
                    continue
                tr_s = f.get(pre + "transferred", "").strip()
                if tr_s and not (net_s and qip_s):
                    transferred = parse_amounts(tr_s)[0]
                else:
                    pct = float(f.get(pre + "pct") or retain_pct_for(conn, person["id"], new_date))
                    transferred = money(gross - gross * pct / 100)
                checks.append((person["id"], gross, transferred, money(gross - transferred),
                               net_pay, qip_gross, qip_net))
            except (ValueError, IndexError):
                errors.append(f"{person['name']}'s paycheck amount isn't a number.")
        # Payments: one box per payee; "a+b" becomes two lines.
        pays = []
        for key, val in f.items():
            if key.startswith("pay_") and val.strip():
                payee_id = int(key[4:])
                try:
                    for a in parse_amounts(val):
                        pays.append((payee_id, a, f.get(f"note_{payee_id}", "").strip()))
                except ValueError:
                    name = conn.execute("SELECT name FROM payees WHERE id = ?", (payee_id,)).fetchone()
                    errors.append(f"Amount for {name['name'] if name else 'a payee'} isn't a number: {val}")
        other = []
        for amt, note in zip(f.getlist("other_amount"), f.getlist("other_note")):
            if amt.strip():
                try:
                    other += [(a, note.strip()) for a in parse_amounts(amt)]
                except ValueError:
                    errors.append(f"Other income amount isn't a number: {amt}")
        if not errors and new_date != period["date"] and conn.execute(
                "SELECT 1 FROM periods WHERE date = ? AND id != ?", (new_date, pid)).fetchone():
            errors.append("Another pay period already has that date.")
        if errors:
            for e in errors:
                flash(e, "error")
            return redirect(url_for("main.period_edit", pid=pid))
        conn.execute("UPDATE periods SET date = ?, notes = ? WHERE id = ?",
                     (new_date, f.get("notes", "").strip(), pid))
        for t in ("paychecks", "payments", "other_income"):
            conn.execute(f"DELETE FROM {t} WHERE period_id = ?", (pid,))
        conn.executemany("INSERT INTO paychecks(period_id, person_id, gross, transferred, retained, "
                         "net_pay, qip_gross, qip_net) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         [(pid, *c) for c in checks])
        conn.executemany("INSERT INTO payments(period_id, payee_id, amount, note) VALUES (?, ?, ?, ?)",
                         [(pid, *p) for p in pays])
        conn.executemany("INSERT INTO other_income(period_id, amount, note) VALUES (?, ?, ?)",
                         [(pid, *o) for o in other])
        conn.commit()
        flash("Saved.", "ok")
        return redirect(url_for("main.period_edit", pid=pid))

    checks = {r["person_id"]: r for r in
              conn.execute("SELECT * FROM paychecks WHERE period_id = ?", (pid,))}
    pay_amounts, pay_notes = defaultdict(list), {}
    for r in conn.execute("SELECT * FROM payments WHERE period_id = ? ORDER BY id", (pid,)):
        pay_amounts[r["payee_id"]].append(r["amount"])
        if r["note"]:
            pay_notes[r["payee_id"]] = r["note"]
    payees = conn.execute("SELECT * FROM payees WHERE active = 1 OR id IN "
                          "(SELECT payee_id FROM payments WHERE period_id = ?) "
                          "ORDER BY sort, name", (pid,)).fetchall()
    other = conn.execute("SELECT * FROM other_income WHERE period_id = ? ORDER BY id", (pid,)).fetchall()
    summary = next(r for r in period_rows(conn) if r["id"] == pid)
    neighbors = conn.execute(
        "SELECT (SELECT id FROM periods WHERE date < ? ORDER BY date DESC LIMIT 1) AS prev, "
        "(SELECT id FROM periods WHERE date > ? ORDER BY date LIMIT 1) AS next",
        (period["date"], period["date"])).fetchone()
    start_pct = {p["id"]: retain_pct_for(conn, p["id"], period["date"]) for p in people}
    return render_template("period_edit.html", period=period, people=people, checks=checks,
                           start_pct=start_pct, qip_pct=float(get_setting(conn, "qip_net_pct") or 70),
                           payees=payees, pay_amounts=pay_amounts, pay_notes=pay_notes,
                           other=other, summary=summary, nav=neighbors)


@bp.route("/periods/<int:pid>/delete", methods=["POST"])
def period_delete(pid):
    conn = get_db()
    p = _period_or_404(conn, pid)
    conn.execute("DELETE FROM periods WHERE id = ?", (pid,))
    conn.commit()
    flash(f"Deleted pay period {p['date']}.", "ok")
    return redirect(url_for("main.periods"))


# ---------------------------------------------------------------- payees
@bp.route("/payees", methods=["GET", "POST"])
def payees():
    conn = get_db()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "add":
            name = request.form.get("name", "").strip()
            if name:
                try:
                    conn.execute("INSERT INTO payees(name, sort) VALUES (?, "
                                 "(SELECT COALESCE(MAX(sort), 0) + 1 FROM payees))", (name,))
                    flash(f"Added {name}.", "ok")
                except Exception:
                    flash("A payee with that name already exists.", "error")
        elif action == "toggle":
            conn.execute("UPDATE payees SET active = 1 - active WHERE id = ?",
                         (int(request.form["id"]),))
        elif action == "rename":
            try:
                conn.execute("UPDATE payees SET name = ? WHERE id = ?",
                             (request.form["name"].strip(), int(request.form["id"])))
            except Exception:
                flash("A payee with that name already exists.", "error")
        conn.commit()
        return redirect(url_for("main.payees"))
    rows = conn.execute("""
        SELECT y.*, COUNT(m.id) AS n, COALESCE(SUM(m.amount), 0) AS total,
               MAX(p.date) AS last_date
        FROM payees y LEFT JOIN payments m ON m.payee_id = y.id
        LEFT JOIN periods p ON p.id = m.period_id
        GROUP BY y.id ORDER BY y.active DESC, y.sort, y.name""").fetchall()
    return render_template("payees.html", payees=rows)


# ---------------------------------------------------------------- debts
@bp.route("/debts", methods=["GET", "POST"])
def debts():
    conn = get_db()
    if request.method == "POST":
        a = request.form.get("action")
        try:
            if a == "add":
                did = conn.execute("INSERT INTO debts(name, payee_id, start_date) VALUES (?, ?, ?)",
                                   (request.form["name"].strip(), int(request.form["payee_id"]),
                                    request.form["start_date"])).lastrowid
                for amt in parse_amounts(request.form.get("amount", "")):
                    conn.execute("INSERT INTO debt_charges(debt_id, amount, note) VALUES (?, ?, ?)",
                                 (did, amt, "Starting balance"))
            elif a == "charge":
                for amt in parse_amounts(request.form.get("amount", "")):
                    conn.execute("INSERT INTO debt_charges(debt_id, amount, note) VALUES (?, ?, ?)",
                                 (int(request.form["id"]), amt, request.form.get("note", "").strip()))
            elif a == "toggle":
                conn.execute("UPDATE debts SET closed = 1 - closed WHERE id = ?", (int(request.form["id"]),))
            elif a == "delete":
                conn.execute("DELETE FROM debts WHERE id = ?", (int(request.form["id"]),))
            conn.commit()
        except (ValueError, KeyError):
            flash("Check the amount and date and try again.", "error")
        return redirect(url_for("main.debts"))
    rows = debt_rows(conn)
    open_rows = [d for d in rows if not d["closed"]]
    return render_template("debts.html", debts=rows,
                           total_left=money(sum(d["left"] for d in open_rows)),
                           payees=conn.execute("SELECT * FROM payees ORDER BY name").fetchall(),
                           today=date.today().isoformat())


# ---------------------------------------------------------------- reports
@bp.route("/reports")
def reports():
    conn = get_db()
    periods = period_rows(conn)
    months = monthly_rows(periods)
    years = defaultdict(lambda: {"income": 0.0, "expenses": 0.0, "savings": 0.0, "retained": 0.0, "qip": 0.0})
    for p in periods:
        if p["counted"]:
            y = years[p["date"][:4]]
            for k in ("income", "expenses", "savings", "retained", "qip"):
                y[k] += p[k]
    year_list = sorted(years, reverse=True)
    sel = request.args.get("year", year_list[0] if year_list else "")
    by_payee = conn.execute("""
        SELECT y.name, SUM(m.amount) AS total, COUNT(*) AS n
        FROM payments m JOIN payees y ON y.id = m.payee_id JOIN periods p ON p.id = m.period_id
        WHERE substr(p.date, 1, 4) = ? GROUP BY y.id ORDER BY total DESC""", (sel,)).fetchall()
    payee_total = max((r["total"] for r in by_payee), default=0) or 1
    return render_template("reports.html", years=[(y, {k: money(v) for k, v in years[y].items()})
                                                  for y in year_list],
                           sel=sel, by_payee=by_payee, payee_total=payee_total,
                           months=[m for m in months if m["key"].startswith(sel)])


@bp.route("/export.csv")
def export_csv():
    conn = get_db()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "gross_pay", "retained", "transferred", "other_income", "income",
                "expenses", "savings", "counted_in_savings"])
    for p in period_rows(conn):
        w.writerow([p["date"], p["gross"], p["retained"], p["transferred"], p["other"],
                    p["income"], p["expenses"], p["savings"], "yes" if p["counted"] else "no"])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=pay-periods.csv"})


@bp.route("/export-payments.csv")
def export_payments_csv():
    conn = get_db()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "payee", "amount", "note"])
    for r in conn.execute("""SELECT p.date, y.name, m.amount, m.note FROM payments m
                             JOIN periods p ON p.id = m.period_id JOIN payees y ON y.id = m.payee_id
                             ORDER BY p.date, y.sort"""):
        w.writerow(list(r))
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=payments.csv"})


# ---------------------------------------------------------------- settings
@bp.route("/settings", methods=["GET", "POST"])
def settings():
    conn = get_db()
    if request.method == "POST":
        try:
            set_setting(conn, "opening_savings", money(parse_amounts(request.form["opening_savings"])[0]))
            date.fromisoformat(request.form["savings_start_date"])
            set_setting(conn, "savings_start_date", request.form["savings_start_date"])
            set_setting(conn, "pay_frequency_days", int(request.form["pay_frequency_days"]))
            if request.form.get("qip_net_pct"):
                set_setting(conn, "qip_net_pct", float(request.form["qip_net_pct"]))
            for person in conn.execute("SELECT id FROM people").fetchall():
                pct = request.form.get(f"pct_{person['id']}")
                name = request.form.get(f"name_{person['id']}", "").strip()
                if pct:
                    conn.execute("UPDATE people SET default_retain_pct = ? WHERE id = ?",
                                 (float(pct), person["id"]))
                if name:
                    conn.execute("UPDATE people SET name = ? WHERE id = ?", (name, person["id"]))
            new = request.form.get("new_person", "").strip()
            if new:
                conn.execute("INSERT INTO people(name) VALUES (?)", (new,))
            conn.commit()
            flash("Settings saved.", "ok")
        except (ValueError, IndexError, KeyError):
            flash("Check the numbers and dates and try again.", "error")
        return redirect(url_for("main.settings"))
    return render_template("settings.html",
                           seed=seed_summary(current_app.config["SEED_FILE"] or ""),
                           opening=get_setting(conn, "opening_savings"),
                           start=get_setting(conn, "savings_start_date"),
                           freq=get_setting(conn, "pay_frequency_days"),
                           qip_pct=get_setting(conn, "qip_net_pct"),
                           people=conn.execute("SELECT * FROM people ORDER BY id").fetchall(),
                           has_password=login_enabled(conn),
                           guest_on=bool(_guest_hash(conn)),
                           tf_admin=sec.twofa_enabled(conn, "admin"), tf_guest=sec.twofa_enabled(conn, "guest"),
                           tf_admin_left=sec.recovery_left(conn, "admin"),
                           tf_guest_left=sec.recovery_left(conn, "guest"),
                           set_in_app=bool(_stored_hash(conn)))
