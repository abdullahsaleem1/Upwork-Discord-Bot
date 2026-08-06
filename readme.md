# Upwork Discord Bot (Job Scraper + Notifier)

A Python automation that monitors Upwork job listings for configured keywords and posts new jobs into Discord channels. It stores a deduplicated history in SQLite.

## What it does

- Fetches job listings from Upwork for multiple keywords (fast HTTP GraphQL requests).
- Posts new jobs to Discord using rich embeds.
- Creates a thread per job to keep the full description/details tidy.
- Deduplicates jobs per keyword in a local SQLite database (`upwork_jobs.db`).
- Refreshes Upwork session cookies/tokens in the background using a real browser session (SeleniumBase) so the HTTP scraper can keep working.

## Project layout

- [main.py](main.py) — orchestrator (Discord + token refresher + scraping loop)
- [scraper/upwork_scraper.py](scraper/upwork_scraper.py) — HTTP job fetch + optional details fetch
- [auth/cookie_manager.py](auth/cookie_manager.py) — reads/writes `upwork_cookies.json`, drives browser refresh
- [auth/token_refresher.py](auth/token_refresher.py) — async background refresh loop
- [bot/discord_client.py](bot/discord_client.py) — Discord bot client (channel management + posting)
- [database/db_manager.py](database/db_manager.py) — SQLite storage + dedupe
 

## Prerequisites

- Windows/macOS/Linux
- Python **3.10+**
- Google Chrome (recommended) for the browser-based refresh
- A Discord bot token

## Installation

1) Create and activate a virtual environment

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
```

2) Install dependencies

```powershell
pip install -r requirements.txt
```

## Configuration

### 1) Discord token (`.env`)

Copy the provided example and fill in your token:

```powershell
Copy-Item .env.example .env
```

Then edit `.env`:

```env
DISCORD_TOKEN=YOUR_DISCORD_BOT_TOKEN
# Optional (defaults to upwork_jobs.db)
# DB_FILE=upwork_jobs.db
```

Required Discord permissions (recommended):

- View Channels
- Send Messages
- Embed Links
- Create Public Threads
- Manage Channels (only needed if you want auto-create channels)

### 2) Keywords (`config.json`)

Keywords are configured in [config.json](config.json):

```json
{
  "search_queries": [
    {"keyword": "python", "channel_id": "123456789012345678"}
  ],
  "fetch_interval_seconds": 60,
  "jobs_per_fetch": 10,
  "fetch_details": false,
  "token_refresh_hours": 11
}
```

- `fetch_interval_seconds` — how often each keyword is scanned (default `60`).
- `jobs_per_fetch` — how many newest jobs are checked per keyword per cycle.
- `fetch_details` — enable/disable the full job-details request (description, client info) for every new job. **Currently `false`** because Upwork gates the details GraphQL fields behind a *logged-in* oauth2 scope; with a visitor session the details call returns a scope error for every job. Set to `true` only if you run the refresh with a logged-in account (see "Details vs visitor session" below).

#### Keyword → channel mapping workflow

You can manage keywords in either of these ways:

- **Edit `config.json`** directly (set `keyword` and `channel_id`).
- **Discord-first workflow** (recommended):
  1. Create a Discord category named **`upwork`**.
  2. Create text channels inside it like `upwork-python`, `upwork-data-analyst`, etc.
  3. On startup (and when new channels are created), the bot will derive the keyword from the channel name and merge it into `config.json`.

This is designed so non-technical users can add keywords by creating channels.

## Upwork authentication (cookies + token)

The HTTP scraper uses a Bearer token and cookies taken from a real Upwork session. These are stored locally in `upwork_cookies.json`.

### Refresh cookies/tokens

Run the cookie refresh utility (opens a browser session):

```powershell
python -m auth.cookie_manager --refresh
```

Headless mode (runs without a visible browser window):

```powershell
python -m auth.cookie_manager --refresh --headless
```

Show current status:

```powershell
python -m auth.cookie_manager --show
```

Notes:

- If Upwork requires an interactive login/challenge, run refresh **without** `--headless`.
- `upwork_cookies.json` is sensitive (it represents your session). Keep it private.

## Details vs visitor session

- **Search** works with a visitor (logged-out) session via `curl_cffi` (Chrome TLS/fingerprint impersonation).
- **Job details** (full description, client info, proposals) are gated behind logged-in oauth2 scopes. With the current visitor session, `fetch_full_details` returns a scope error, so `fetch_details` is set to `false` and threads show the search snippet. To enable full details you need a logged-in token from a refresh that starts from an authenticated session; there is no visitor-token workaround for these fields.

## Troubleshooting

### `403 Forbidden` / Cloudflare on search

Upwork blocks plain `httpx`/`requests` because they expose a non-Chrome TLS fingerprint. The scraper uses `curl_cffi` with `impersonate="chrome"` to match a real Chrome fingerprint, and only sends headers it would actually send. If you still see 403s:

1. Run the probe to see the raw status/body:

```powershell
python -m scraper.upwork_scraper --keyword "python" --count 3 --probe
```

2. A 200 with results means the session is fine.
3. If the search request is 403 but your browser works, refresh the cookies (`python -m auth.cookie_manager --refresh`), then re-probe.

### Details request returns a scope/permissions error

This is expected with a visitor session (see "Details vs visitor session"). It does not affect job posting — the bot degrades to the search snippet.

### Session expiry (401 on search)

The bot auto-triggers a browser refresh and retries. You can also force one:

```powershell
python -m auth.token_refresher --force
```

### Everything is `No new jobs found`

Run the one-keyword test to isolate scraper vs database:

```powershell
python -m scraper.upwork_scraper --keyword "python" --count 10
```

If results appear but the bot reports nothing new, existing jobs were already marked seen. To start fresh or seed:

```powershell
python -m database.db_manager --clear
python -m database.db_manager --mark-current-seen --count 5
```

(`--clear` wipes previously seen jobs so they get re-posted; `--mark-current-seen` pre-seeds the DB with currently-live jobs so old listings are not re-posted after a DB reset.)

## Running the bot

```powershell
python main.py
```

What to expect:

- Logs go to `bot.log` and the console.
- The bot continuously cycles through keywords, posts new jobs, and sleeps for `fetch_interval_seconds`.
- If Upwork returns 401/403, the bot triggers an immediate refresh and retries once.

## Usage examples

### Test the scraper for one keyword

```powershell
python -m scraper.upwork_scraper --keyword "python" --count 10
```

### Run a one-off refresh check

```powershell
python -m auth.token_refresher --once
```

### Force a refresh now

```powershell
python -m auth.token_refresher --force
```

## Technologies used

- Python 3.10+
- `asyncio`
- `discord.py`
- `curl_cffi` (async HTTP client with Chrome TLS impersonation)
- SeleniumBase (browser automation for refreshing cookies/tokens)
- SQLite (via `sqlite3`)
- `python-dotenv`

## Security notes

- `.env`, `upwork_cookies.json`, and `upwork_auth_status.json` are intentionally ignored by Git (see [.gitignore](.gitignore)). Do not commit/share them. Only `.env.example` is committed as a template.
- Treat Discord tokens and Upwork cookies like passwords.

## Legal / Terms

This project automates job search requests against Upwork and depends on reverse-engineered request shapes. Make sure your usage complies with Upwork's Terms of Service and any applicable laws.

## License

Licensed under the MIT License. See [LICENSE](LICENSE).
