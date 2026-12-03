from app import create_app
from app.bank import start_scheduler

app = create_app()
start_scheduler(app)   # downloads bank transactions every BANK_SYNC_HOURS hours

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000, debug=True)
