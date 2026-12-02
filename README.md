# razer_account

Track Razer Gold order history across several accounts, and answer one
question at a glance: **was an order created today (or in any date range),
and what was it?**

You add a Razer account with its email and password. The app signs in with a
headless browser, saves the session, and pulls that account's transaction
history into a local database. The orders then show up in a server-side
DataTable with Select2 filters, date presets and full-text search.

---

## What it does

- **Multi-account** — add as many Razer Gold accounts as you need, each with
  its own region and optional 2FA secret.
- **Headless login** — Playwright signs in, works through Razer's cookie
  banner, newsletter popup, terms modal and 2FA prompt, then stores the
  cookies. No window opens.
- **Order sync** — pulls `gold.razer.com/api/transactions/history` into
  SQLite. Re-syncing updates existing rows instead of duplicating them.
- **"Created today?"** — the dashboard leads with a yes/no banner naming the
  count and which accounts it came from.
- **Date filtering** — Today / Yesterday / Last 7 / Last 30 / This month
  presets, plus an explicit from–to range.
- **DataTable** — paging, sorting and searching all run server-side, so a
  large history stays fast.
- **Select2 filters** — account, status and transaction type.
- **Calendar** — a month view colour-coded per day (green = all clean, amber
  = something pending, red = something failed). Click a day to open the table
  filtered to that date.
- **Order detail** — a modal with the full breakdown, fetched live from Razer
  the first time and cached after that.
- **Encrypted credentials** — Razer passwords and TOTP secrets are encrypted
  at rest with a key kept outside the database.

---

## Setup

### 1. Install

```powershell
cd E:\razer_account
python -m venv venv
venv\Scripts\python.exe -m pip install -r requirements.txt
venv\Scripts\python.exe -m playwright install chromium
```

### 2. Configure

Copy `.env.example` to `.env`, then generate the encryption key:

```powershell
venv\Scripts\python.exe manage.py generate_key
```

Paste the printed `RAZER_ENCRYPTION_KEY=...` line into `.env`, and set
`DJANGO_SECRET_KEY` to a long random string.

> Changing `RAZER_ENCRYPTION_KEY` later makes already-stored Razer passwords
> unreadable — they would need re-entering. Back it up.

### 3. Database and dashboard user

```powershell
venv\Scripts\python.exe manage.py migrate
venv\Scripts\python.exe manage.py seed_regions
venv\Scripts\python.exe manage.py createsuperuser
```

### 4. Run

```powershell
venv\Scripts\python.exe manage.py runserver 8042
```

Open <http://127.0.0.1:8042/> and sign in with the superuser you just made.
That login is the dashboard's own account — it is not a Razer account.

---

## Daily use

1. **Razer Accounts → Add account.** Enter the Razer email and password. If
   the account has 2FA on, its TOTP secret is required: a headless login has
   no way to ask you for a code.
2. **Log in** (the arrow button). Playwright signs in and saves the session.
   This takes up to a minute and the page will sit there while it runs.
3. **Sync** (the refresh button) pulls that account's order history.
4. **Orders** shows the result. The banner at the top answers "anything
   today?"; the presets and date fields cover any other range.
5. **Calendar** is the same data by month, for spotting which days had
   activity or trouble at a glance.

Use **Sync all accounts** afterwards to refresh every logged-in account at
once.

### Seeing it without a real account

```powershell
venv\Scripts\python.exe manage.py seed_demo
venv\Scripts\python.exe manage.py seed_demo --clear
```

Creates three sample accounts and ~75 orders spread over the last 45 days,
some dated today. `--clear` removes only that sample data.

### Scheduled sync

For an unattended refresh, point Windows Task Scheduler at:

```powershell
E:\razer_account\venv\Scripts\python.exe E:\razer_account\manage.py sync_orders --incremental
```

`--incremental` stops at the first history page with nothing new, which keeps
a frequent job cheap. Leave it off for a full re-import.

---

## How it works

```
accounts/
├── crypto.py              Fernet encryption for stored credentials
├── models.py              Region, RazerAccount, Order, SyncRun
├── forms.py               Account form (write-only password) + filter bar
├── views.py               Dashboard, DataTables + calendar endpoints, detail
└── razer/
    ├── login.py           Playwright headless sign-in
    ├── session.py         Cookie jar -> requests.Session + access token
    └── orders.py          History API -> Order rows
```

**Sessions, not passwords.** A successful login writes a cookie jar to
`sessions/account_<id>/`. Every later API call rebuilds a `requests.Session`
from those cookies and mints a fresh access token from Razer's SSO endpoint,
so the password is only replayed when the cookies finally stop working.

**Why sync to a database.** Razer's history endpoint is paged newest-first
and takes no date parameter, so date filtering has to happen on our side
anyway. Once the rows are local, "was there an order today?" is one indexed
query, the table can page and sort server-side, and the history survives a
session expiring.

**Timestamps.** Razer sends UTC, sometimes without a timezone marker. A naive
value is read as UTC rather than local time — guessing otherwise would shift
every row by hours and quietly break the "today" filter. Display and date
filtering then use your local calendar day, set by `TIME_ZONE` in `.env`.

**Credential storage.** Razer offers no API key for this, so the password has
to stay recoverable for the browser to replay. It is encrypted with a Fernet
key held in `.env`, never rendered back into any page, and a copied
`db.sqlite3` on its own is not enough to sign in anywhere.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Login times out | Check `sessions/account_<id>/login_failure.png` — the screenshot shows what Razer actually displayed. Set `RAZER_HEADLESS=False` in `.env` to watch it happen. |
| "Razer rejected the sign-in" | Wrong password, or the account needs a captcha. Re-enter the password; if a captcha is involved, run with `RAZER_HEADLESS=False` and complete it by hand. |
| "asked for a 2FA code but no TOTP secret is stored" | Add the authenticator setup key (the base32 string, not the 6-digit code) to the account. |
| "SSO refused the saved cookies" | The session expired. Press Log in on that account again. |
| Sync finds nothing new | Expected if nothing was ordered. Check **Sync History** to confirm the run succeeded. |
| Orders missing beyond a certain age | Raise `RAZER_SYNC_MAX_PAGES` in `.env`; a sync walks at most that many history pages. |

Logs are in `logs/razer_account.log`, and every sync attempt — success or
failure — is recorded under **Sync History**.

---

## Notes

- Built against the same Razer endpoints as the existing `razer_bot` project,
  but standalone: its own database, settings and virtualenv.
- SQLite is the default. For more than a handful of accounts syncing
  concurrently, switch `DATABASES` to PostgreSQL.
- Login and sync run inline in the request. That is fine for hands-on use; if
  you need many accounts synced at once, move those two calls onto a worker.
- `DEBUG=True` and the bundled `.env` are development settings. Set
  `DEBUG=False`, a real `ALLOWED_HOSTS` and a fresh `DJANGO_SECRET_KEY`
  before putting this anywhere shared.
