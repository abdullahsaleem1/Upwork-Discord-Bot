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

Create a file named `.env` in the project root:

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
  "fetch_interval_seconds": 300,
  "jobs_per_fetch": 10,
  "token_refresh_hours": 11
}
```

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
- `httpx` (async HTTP client)
- SeleniumBase (browser automation for refreshing cookies/tokens)
- SQLite (via `sqlite3`)
- `python-dotenv`

## Security notes

- `.env` and `upwork_cookies.json` are intentionally ignored by Git (see [.gitignore](.gitignore)). Do not commit/share them.
- Treat Discord tokens and Upwork cookies like passwords.

## Legal / Terms

This project automates job search requests against Upwork and depends on reverse-engineered request shapes. Make sure your usage complies with Upwork's Terms of Service and any applicable laws.

## License

Licensed under the MIT License. See [LICENSE](LICENSE).
