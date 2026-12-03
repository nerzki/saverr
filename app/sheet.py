"""Read-only spreadsheet view laid out like the original Google Sheet:
LIQUIDATION, EXPENSES, PAYCHECK LIQUIDATION and INCOME-DEBT BALANCE.
Everything is computed from the same data as the rest of the app."""
import csv
import io
from collections import defaultdict

from flask import Blueprint, Response, abort, render_template, request

from .db import (debt_rows, get_db, get_setting, money, month_key, month_label, period_rows,
                 total_savings)

bp = Blueprint("sheet", __name__, url_prefix="/spreadsheet")

TABS = [("liquidation", "Liquidation"), ("expenses", "Expenses"),
        ("paychecks", "Paycheck liquidation"), ("debts", "Income-debt balance")]


def _years(dates):
    return sorted({d[:4] for d in dates}, reverse=True)


def _filter(rows, year):
    return rows if year == "all" else [r for r in rows if r["date"].startswith(year)]


def liquidation(conn):
    periods = [p for p in period_rows(conn) if p["counted"]]
    by_month = defaultdict(float)
    last_in_month = {}
    for p in periods:
        by_month[month_key(p["date"])] += p["savings"]
        last_in_month[month_key(p["date"])] = p["id"]
    rows = []
    for p in periods:
        m = month_key(p["date"])
        rows.append({"date": p["date"], "id": p["id"],
                     "cells": [p["income"], p["expenses"], p["savings"]],
                     "month": month_label(m) if last_in_month[m] == p["id"] else "",
                     "month_total": money(by_month[m]) if last_in_month[m] == p["id"] else None})
    head = ["Income", "Expenses", "Savings"]
    return head, rows


def expenses(conn):
    payees = conn.execute("SELECT id, name FROM payees ORDER BY sort, name").fetchall()
    start = get_setting(conn, "savings_start_date")
    amounts = defaultdict(list)
    for r in conn.execute("""SELECT m.period_id, m.payee_id, m.amount FROM payments m
                             JOIN periods p ON p.id = m.period_id ORDER BY m.id"""):
        amounts[(r["period_id"], r["payee_id"])].append(r["amount"])
    rows = []
    for p in conn.execute("SELECT id, date FROM periods WHERE date >= ? ORDER BY date", (start,)):
        cells = []
        for y in payees:
            vals = amounts.get((p["id"], y["id"]))
            cells.append({"v": money(sum(vals)), "parts": vals} if vals else None)
        rows.append({"date": p["date"], "id": p["id"],
                     "total": money(sum(c["v"] for c in cells if c)), "cells": cells})
    return [y["name"] for y in payees], rows


def paychecks(conn):
    people = conn.execute("SELECT id, name FROM people ORDER BY id").fetchall()
    checks = {(r["period_id"], r["person_id"]): r for r in conn.execute("SELECT * FROM paychecks")}
    rows = []
    for p in conn.execute("SELECT id, date FROM periods ORDER BY date"):
        cells, total = [], 0.0
        for person in people:
            c = checks.get((p["id"], person["id"]))
            if c:
                pct = c["retained"] / c["gross"] * 100 if c["gross"] else 0
                cells.append({"gross": c["gross"], "transferred": c["transferred"],
                              "retained": c["retained"], "pct": pct, "qip": c["qip_net"]})
                total += c["transferred"]
            else:
                cells.append(None)
        if any(cells):
            rows.append({"date": p["date"], "id": p["id"], "cells": cells, "total": money(total)})
    return [p["name"] for p in people], rows


def qip_people(head, rows):
    """Which people have ever had a QIP bonus (only they get a QIP column)."""
    return [i for i in range(len(head)) if any(r["cells"][i] and r["cells"][i]["qip"] for r in rows)]


@bp.route("/")
@bp.route("/<tab>")
def view(tab="liquidation"):
    if tab not in dict(TABS):
        abort(404)
    conn = get_db()
    ctx = {"tabs": TABS, "tab": tab, "total": total_savings(conn)}
    if tab == "debts":
        debts = debt_rows(conn)
        open_debts = [d for d in debts if not d["closed"]]
        return render_template("sheet.html", debts=debts,
                               debt_total=money(sum(d["left"] for d in open_debts)), **ctx)
    head, rows = {"liquidation": liquidation, "expenses": expenses, "paychecks": paychecks}[tab](conn)
    years = _years(r["date"] for r in rows)
    year = request.args.get("year", "all")
    shown = _filter(rows, year)
    if tab == "expenses" and request.args.get("empty") != "show":
        keep = [i for i in range(len(head)) if any(r["cells"][i] for r in shown)]
        head = [head[i] for i in keep]
        shown = [dict(r, cells=[r["cells"][i] for i in keep]) for r in shown]
    qip_cols = qip_people(head, rows) if tab == "paychecks" else []
    return render_template("sheet.html", head=head, rows=shown, years=years, year=year, qip_cols=qip_cols,
                           show_empty=request.args.get("empty") == "show", **ctx)


@bp.route("/<tab>.csv")
def download(tab):
    conn = get_db()
    buf = io.StringIO()
    w = csv.writer(buf)
    if tab == "liquidation":
        head, rows = liquidation(conn)
        w.writerow(["Date", *head, "Month", "Monthly total"])
        for r in rows:
            w.writerow([r["date"], *[f"{v:.2f}" for v in r["cells"]], r["month"],
                        "" if r["month_total"] is None else f"{r['month_total']:.2f}"])
        w.writerow([])
        w.writerow(["Total savings", f"{total_savings(conn):.2f}"])
    elif tab == "expenses":
        head, rows = expenses(conn)
        w.writerow(["Date", "Expenses", *head])
        for r in rows:
            w.writerow([r["date"], f"{r['total']:.2f}",
                        *["" if c is None else f"{c['v']:.2f}" for c in r["cells"]]])
    elif tab == "paychecks":
        head, rows = paychecks(conn)
        qcols = qip_people(head, rows)
        cols = ["Date"]
        for i, n in enumerate(head):
            cols += [f"{n}'s Pay", "Amount Transferred", "Retained", "%"] + (["Net QIP"] if i in qcols else [])
        w.writerow(cols + ["Total Transferred"])
        for r in rows:
            line = [r["date"]]
            for i, c in enumerate(r["cells"]):
                line += ["", "", "", ""] if c is None else [
                    f"{c['gross']:.2f}", f"{c['transferred']:.2f}", f"{c['retained']:.2f}", f"{c['pct']:.2f}"]
                if i in qcols:
                    line.append(f"{c['qip']:.2f}" if c and c["qip"] else "")
            w.writerow(line + [f"{r['total']:.2f}"])
    elif tab == "debts":
        w.writerow(["Debt", "Paid off", "Balance left"])
        for d in debt_rows(conn):
            if not d["closed"]:
                w.writerow([d["name"], f"{d['paid']:.2f}", f"{d['left']:.2f}"])
    else:
        abort(404)
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=saverr-{tab}.csv"})
