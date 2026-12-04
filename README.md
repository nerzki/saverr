# Saverr

A small QuickBooks-style app for tracking paychecks, bills, savings and debt payoff.
It replaces the "Monthly Savings & Expenses Liquidation" Google Sheet. All the sheet's
history (Sep 2017 – Nov 2026) is imported the first time the app starts.

- **Dashboard**: total savings, this month, this year, debt left, and a monthly savings chart
- **Pay periods**: one screen per payday to enter both paychecks, other income and every bill
- **Debts**: balance, amount paid and amount left for each debt, with progress bars
- **Payees**: add, rename or hide bills
- **Reports**: totals by year and month, spending by payee, and CSV downloads

Totals are calculated from what you enter, so there are no formulas to copy or break.

## Install with Docker Compose

Like Radarr or Sonarr: make a folder on your server, add one file, start it.

```bash
mkdir saverr && cd saverr
curl -O https://raw.githubusercontent.com/nerzki/saverr/main/docker-compose.yml
# open docker-compose.yml and change APP_PASSWORD and SECRET_KEY
docker compose up -d
```

Open **http://<server-ip>:8000** and log in with your `APP_PASSWORD`.

**Bring in your spreadsheet history (first start only):** before the first `docker compose up`,
make a `seed` folder next to `docker-compose.yml` and put `seed_data.json` in it. On the first start
Saverr imports it; after that your data lives in `data/budget.db`, and the
seed file can be deleted. Skip this to start with an empty app.

**Update:** `docker compose pull && docker compose up -d` (your data in `data/` is kept).

**Private repo?** GitHub images for private repos are private too. Either make the package
public on GitHub (Your profile → Packages → saverr → Package settings → Change visibility; the
image contains only code, never your data), or log the server in once with
`docker login ghcr.io -u <github-username>` and a personal access token that has `read:packages`.

Images are built for both regular PCs (amd64) and Raspberry Pi / ARM (arm64).

### Changing the password

`APP_PASSWORD` is the first password. To change it, go to **Settings → Change password**.
The new one is stored (hashed) in Saverr's database, so the `APP_PASSWORD` line is ignored
from then on, and every other browser or phone has to log in again.

Forgot it? Add `- RESET_PASSWORD=true` to the compose `environment`, redeploy, and log in
with `APP_PASSWORD`. Then remove the line and redeploy again (left in, it resets on every restart).

### Bank sync (optional, read-only)

Saverr can download transactions from your bank through [Plaid](https://plaid.com) and let
you sort them into bills, paychecks and other income. Nothing reaches your pay periods
until you approve it on **Bank → Review**.

- **Read-only.** Saverr only asks Plaid for transactions and balances. It never sees your bank
  password and has no way to move money.
- **Encrypted.** The Plaid connection token is encrypted with your `SECRET_KEY` before it's saved.
  Set a real `SECRET_KEY` before linking, and **don't change it afterwards** (Saverr couldn't
  read the saved connection and you'd have to link the bank again).
- **Free.** Plaid's Trial plan is free for US/Canada with up to 10 bank connections, for good.
  Disconnecting doesn't give a connection back, so when a bank asks you to log in again, use
  **Reconnect**, not Disconnect + Link.

Setup:
1. Sign up at [dashboard.plaid.com](https://dashboard.plaid.com/signup) and finish the identity check.
2. In **Developers → Keys**, copy the **client_id** and the **Production** secret.
3. Add to the compose `environment` and redeploy:
   ```yaml
         - PLAID_CLIENT_ID=your-client-id
         - PLAID_SECRET=your-production-secret
   ```
4. Open **Bank → Link a bank** on a computer (not a phone) and log in through Plaid's window.

Saverr only watches **checking and savings** accounts: Plaid's window only offers those, and
any other account that comes through (a credit card, say) starts out skipped on the Bank page.

Saverr syncs every 6 hours (`BANK_SYNC_HOURS`; `0` turns automatic sync off) and has a
**Sync now** button. Pending transactions wait until they post. On the review page:
- **Bill** adds a payment to that bill in the pay period the transaction falls in.
- **Paycheck** records the deposit as that person's pay and applies their retain % (Settings).
- **Other income** for refunds, gifts, transfers in that count as income.
- **Ignore** for transfers between your own accounts.
- Tick **remember** to save a rule (e.g. `COMCAST` → Comcast) so future ones come pre-sorted.
- Transactions after your last pay date create the next pay period automatically.
- **Undo** under "Recently saved" takes an entry back out.

**Start date.** Bank transactions dated before your bank start date (Bank page) are set aside,
because your own records already cover them. When you first link a bank it's set to the day after
your last pay period. Changing it takes any approved transactions before the new date back out.

**Start over.** Settings → *Start over from spreadsheet* replaces every pay period, paycheck, bill
and debt with what's in `seed/seed_data.json`. It keeps your password, your linked banks (no new
Plaid connection used) and downloaded bank transactions. Deleting `data/budget.db` instead would
also delete the bank link.

To try it with fake data first, use the Sandbox secret and add `- PLAID_ENV=sandbox`
(log in with `user_good` / `pass_good`).

### Guest login (view only)

In **Settings → Guest access**, set a second password for someone who should only look, such
as a partner. They log in on the same page and see the Dashboard, Pay periods, Debts, Reports
and Spreadsheet, with every edit locked; Bank, Payees and Settings are hidden. Changing the
guest password or turning guest access off logs them out.

### Login protection and two-step login

- **Attempt limit:** 5 wrong passwords or codes from one address within 15 minutes lock that
  address out for 15 minutes.
- **Two-step login:** Settings → *Two-step login* → **Set up**, scan the QR code with an
  authenticator app (Google/Microsoft Authenticator, or the iPhone Passwords app), and save the
  8 recovery codes. The guest login can have its own; set it up there with their phone.
  "Remember this device" skips the code for 30 days on that browser.
- Locked out of two-step login? Add `- RESET_2FA=true` to the compose environment, redeploy,
  log in, then remove it again.
- New passwords must be at least 12 characters.

### Reaching it away from home

Use [Tailscale](https://tailscale.com) or your VPN rather than opening port 8000 on your router.

To make it reachable from anywhere without the Tailscale app, **Tailscale Funnel** gives it a
public `https://<machine>.<tailnet>.ts.net` address. On the machine running Docker:
`sudo tailscale funnel --bg 8000`. Before you do, turn on two-step login, use long passwords,
and add `- TRUST_PROXY=true` to the compose environment so the attempt limit sees each
visitor's own address. Turn it off with `sudo tailscale funnel --https=443 off`.
The login is a single shared password, which is fine on a home network but not meant to be
exposed to the internet.

### Building it yourself instead

```bash
git clone https://github.com/nerzki/saverr.git && cd saverr
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

## Back up

Everything is in one file: `data/budget.db`. Copy it somewhere safe (or stop the app and
copy the whole `data` folder). To restore, put the file back and start the app.

Reports → *Download pay periods (CSV)* and *Download payments (CSV)* also give you
spreadsheet copies you can open in Excel or Google Sheets.

## Entering a payday

1. Click **+ New pay period** (the date is filled in two weeks after the last one).
2. Type each person's pay. Transferred fills in from the retain % (default 10%, change it in Settings).
3. Type what you paid each bill. Paid a bill twice? Type `120+45.50`.
4. Put anything extra (bonus, tax refund, transfer in) under **Other income** with a note.
5. **Save pay period**.

## How the numbers work (same as the sheet)

- Income = transferred pay + other income (retained pay is not counted)
- Savings = income − expenses
- Total savings = opening balance ($16,104.31) + savings from every pay period on or after Jun 22, 2018
- Debt left = charges − payments to that debt's payee since its start date

Opening balance and the start date can be changed in Settings.
Pay periods from Sep 2017 – Jun 2018 have paychecks but no bills, so they're kept but not counted, as in the sheet.

The imported history matches the sheet to the cent: total savings $8,969.64, debt left $7,777.95.
`pytest` checks this (see Development).

## How the image gets published

`.github/workflows/docker.yml` runs the tests on every push, then builds the image and
publishes it to `ghcr.io/nerzki/saverr` (`latest` from the main branch, plus a version tag
when you push a tag like `v1.0.0`). `.gitignore` keeps `data/`, `.env` and `seed/*.json`
out of git, so your financial history is never uploaded.

## Development (without Docker)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
flask --app wsgi run --debug       # http://127.0.0.1:5000, no password unless APP_PASSWORD is set
```

Code layout: `app/db.py` (database and all calculations), `app/views.py` (pages),
`app/templates/` (HTML), `app/static/` (CSS and a little JavaScript).
