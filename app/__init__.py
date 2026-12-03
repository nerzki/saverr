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
    if os.environ.get("RESET_PASSWORD", "").lower() in ("1", "true", "yes"):
        conn.execute("DELETE FROM settings WHERE key = 'password_hash'")
        conn.execute("INSERT INTO settings(key, value) VALUES ('password_version', '0') "
                     "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1")
        conn.commit()
        app.logger.warning("RESET_PASSWORD is set: in-app password cleared, using APP_PASSWORD.")
    conn.close()

    app.teardown_appcontext(db.close_db)

    from . import views
    app.register_blueprint(views.bp)
    views.register_filters(app)
    return app
