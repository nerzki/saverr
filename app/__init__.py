import os

from flask import Flask

from . import db


def create_app(test_config=None):
    app = Flask(__name__)
    data_dir = os.environ.get("DATA_DIR", os.path.join(app.root_path, "..", "data"))
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "change-me"),
        DATABASE=os.path.join(data_dir, "budget.db"),
        APP_PASSWORD=os.environ.get("APP_PASSWORD", ""),
        PLAID_CLIENT_ID=os.environ.get("PLAID_CLIENT_ID", ""),
        PLAID_SECRET=os.environ.get("PLAID_SECRET", ""),
        PLAID_ENV=os.environ.get("PLAID_ENV", "production"),
        PLAID_BASE_URL=os.environ.get("PLAID_BASE_URL") or None,
        TRUST_PROXY=os.environ.get("TRUST_PROXY", "").lower() in ("1", "true", "yes"),
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_HTTPONLY=True,
        BANK_SYNC_HOURS=os.environ.get("BANK_SYNC_HOURS", "6"),
        SEED_FILE=os.environ.get("SEED_FILE",
                                 os.path.join(app.root_path, "..", "seed", "seed_data.json")),
    )
    if test_config:
        app.config.update(test_config)
    os.makedirs(os.path.dirname(app.config["DATABASE"]), exist_ok=True)

    # Create tables, and on the very first run load the spreadsheet history.
    conn = db.connect(app.config["DATABASE"])
    db.init_db(conn)
    if db.is_empty(conn) and app.config["SEED_FILE"] and os.path.exists(app.config["SEED_FILE"]):
        db.import_seed(conn, app.config["SEED_FILE"])
        app.logger.info("Imported history from %s", app.config["SEED_FILE"])
    if os.environ.get("RESET_2FA", "").lower() in ("1", "true", "yes"):
        for role in ("admin", "guest"):
            for k in ("secret", "last", "recovery"):
                conn.execute("DELETE FROM settings WHERE key = ?", (f"twofa_{role}_{k}",))
            conn.execute("INSERT INTO settings(key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE "
                         "SET value = CAST(value AS INTEGER) + 1", (f"twofa_{role}_version",))
        conn.commit()
        app.logger.warning("RESET_2FA is set: two-step login turned off for every login.")
    if os.environ.get("RESET_PASSWORD", "").lower() in ("1", "true", "yes"):
        conn.execute("DELETE FROM settings WHERE key = 'password_hash'")
        conn.execute("INSERT INTO settings(key, value) VALUES ('password_version', '0') "
                     "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1")
        conn.commit()
        app.logger.warning("RESET_PASSWORD is set: in-app password cleared, using APP_PASSWORD.")
    conn.close()

    app.teardown_appcontext(db.close_db)

    from . import bank, sheet, views
    app.register_blueprint(views.bp)
    app.register_blueprint(bank.bp)
    app.register_blueprint(sheet.bp)
    views.register_filters(app)
    return app
