import sys
import os
import signal
import logging
import json
import asyncio
from contextlib import suppress
from pathlib import Path
from datetime import datetime
from dotenv import load_dotenv

# Path setup
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Load environment variables
load_dotenv()

# Safe logging setup for Windows.
# Some Windows terminals can throw UnicodeEncodeError when printing arbitrary job titles.
# We intentionally degrade unprintable characters (replace with '?') instead of letting
# logging crash the whole bot.
class SafeStreamHandler(logging.StreamHandler):
    def emit(self, record):
        try:
            msg = self.format(record)
            safe_msg = msg.encode('ascii', errors='replace').decode('ascii')
            self.stream.write(safe_msg + self.terminator)
            self.flush()
        except:
            # Logging should never take down the app.
            pass

logging.basicConfig(level=logging.INFO, handlers=[])
logger = logging.getLogger()
logger.setLevel(logging.INFO)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')

file_handler = logging.FileHandler('bot.log', encoding='utf-8')
file_handler.setFormatter(formatter)
logger.addHandler(file_handler)

console_handler = SafeStreamHandler(sys.stdout)
console_handler.setFormatter(formatter)
logger.addHandler(console_handler)

log = logging.getLogger(__name__)

# Component Imports
from scraper.upwork_scraper import UpworkScraper
from database.db_manager import DatabaseManager
from auth.token_refresher import AsyncTokenRefresher
from auth.cookie_manager import CookieManager
from bot.discord_client import UpworkDiscordBot
from utils.memory_monitor import MemoryMonitor

class UpworkBotOrchestrator:
    def __init__(self):
        self.config_path = str(Path(__file__).resolve().parent / 'config.json')
        self.config = self._load_config()
        self.db = DatabaseManager()
        refresh_threshold = self.config.get('token_refresh_hours')
        self.cookie_manager = CookieManager(
            refresh_threshold_hours=refresh_threshold if refresh_threshold else None
        )
        self.token_refresher = AsyncTokenRefresher(self.cookie_manager)
        self.scraper = UpworkScraper(self.cookie_manager) # Updated to use cookie_manager
        self.memory_monitor = MemoryMonitor()
        self._last_db_cleanup = None
        
        # Discord Bot Initialization
        initial_mappings: dict[str, str] = {}
        for q in self.config.get('search_queries', []) or []:
            if not isinstance(q, dict):
                continue
            keyword = q.get('keyword')
            channel_id = q.get('channel_id')
            if not keyword or not channel_id:
                continue
            initial_mappings[str(keyword)] = str(channel_id)

        self.discord_bot = UpworkDiscordBot(
            token=os.getenv("DISCORD_TOKEN"),
            channel_mappings=initial_mappings,
            config_path=self.config_path,
            category_name='upwork'
        )
        
        self.running = False
        self.token_refresher_task: asyncio.Task | None = None

    def _load_config(self):
        with open(self.config_path, 'r', encoding='utf-8') as f:
            return json.load(f)

    def _save_config_atomic(self) -> None:
        config_file = Path(self.config_path)
        tmp_file = config_file.with_suffix(config_file.suffix + '.tmp')
        with tmp_file.open('w', encoding='utf-8') as f:
            json.dump(self.config, f, indent=2)
        # Atomic replace prevents half-written JSON if the process is interrupted, and
        # also avoids transient read errors while other tasks reload config.json.
        os.replace(tmp_file, config_file)

    async def start(self):
        self.running = True
        log.info("🚀 Starting Upwork Discord Bot Orchestrator (Balanced Mode)...")
        
        # 1. Start Discord Bot
        if os.getenv("DISCORD_TOKEN"):
            logged_in = await self.discord_bot.start()
            if not logged_in:
                log.warning("Discord bot failed to log in; continuing in 'Log Only' mode.")
            else:
                # 1.0 Startup sync: scan existing channels under category `upwork` and merge into config.json
                try:
                    await self.discord_bot.sync_keywords_from_category()
                    self.config = self._load_config()
                except Exception as e:
                    log.warning(f"Startup keyword sync failed; continuing with current config: {e}")
                
                # 1.1 AUTO-SETUP: Ensure channels exist for keywords
                keywords = [q.get('keyword') for q in (self.config.get('search_queries', []) or []) if isinstance(q, dict) and q.get('keyword')]
                updated_mappings = await self.discord_bot.ensure_keywords_channels(keywords)
                
                # 1.2 Save newly created IDs back to config.json
                config_changed = False
                for query_obj in self.config['search_queries']:
                    kw = query_obj['keyword']
                    if kw in updated_mappings and query_obj.get('channel_id') != updated_mappings[kw]:
                        query_obj['channel_id'] = updated_mappings[kw]
                        config_changed = True
                
                if config_changed:
                    log.info("💾 Updating config.json with new Discord channel IDs...")
                    try:
                        latest_config = self._load_config()
                        latest_queries = latest_config.get('search_queries', [])
                        for query_obj in latest_queries:
                            kw = query_obj.get('keyword')
                            if kw in updated_mappings and query_obj.get('channel_id') != updated_mappings[kw]:
                                query_obj['channel_id'] = updated_mappings[kw]
                        latest_config['search_queries'] = latest_queries
                        self.config = latest_config
                    except Exception as e:
                        log.warning(f"Failed to merge latest config before saving; writing current in-memory config: {e}")

                    self._save_config_atomic()
        else:
            log.warning("⚠️ DISCORD_TOKEN not found in .env. Bot will run in 'Log Only' mode.")

        # 2. Start Proactive Token Refresher (The only browser-based component)
        self.token_refresher_task = asyncio.create_task(self.token_refresher.start())

        # 3. Main Scraping Loop
        cycle = 0
        while self.running:
            cycle += 1
            # Hot reload config so newly created channels become keywords without code changes
            try:
                self.config = self._load_config()

                # Keep Discord in-memory mapping synced (for both posting and ensure_keywords_channels)
                new_mappings: dict[str, str] = {}
                for q in self.config.get('search_queries', []) or []:
                    if not isinstance(q, dict):
                        continue
                    keyword = q.get('keyword')
                    channel_id = q.get('channel_id')
                    if not keyword or not channel_id:
                        continue
                    new_mappings[str(keyword)] = str(channel_id)
                self.discord_bot.channel_mappings.clear()
                self.discord_bot.channel_mappings.update(new_mappings)
            except Exception as e:
                log.warning(f"Failed to reload config.json; continuing with previous config: {e}")

            log.info(f"\n{'='*60}\n[CYCLE {cycle}] Starting fast HTTP fetch at {datetime.now().strftime('%H:%M:%S')}\n{'='*60}")

            queries = self.config.get('search_queries', [])
            jobs_per_fetch = self.config.get('jobs_per_fetch', 10)
            total_new_jobs = 0

            if not queries:
                log.warning("No search_queries configured. Create text channels under Discord category 'upwork' (or edit config.json) to add keywords.")
                wait_time = self.config.get('fetch_interval_seconds', 300)
                await asyncio.sleep(wait_time)
                continue
            
            for query_obj in queries:
                if not isinstance(query_obj, dict):
                    continue
                keyword = query_obj.get('keyword')
                if not keyword:
                    continue
                log.info(f"🔍 Fetching: {keyword}")
                
                # Fast HTTP fetch (Phase 1/3).
                # We treat auth/session failures differently from "no results":
                # - None  => token/cookies rejected (trigger refresh)
                # - []    => request succeeded but there were no jobs
                raw_results = await self.scraper.fetch_jobs(search_query=keyword, count=jobs_per_fetch)
                
                if raw_results is None:
                    log.warning(f"Auth issue detected for {keyword}. Triggering immediate refresh.")
                    await self.token_refresher.force_refresh()
                    # Retry once after refresh to avoid forcing multiple refreshes in the same cycle.
                    raw_results = await self.scraper.fetch_jobs(
                        search_query=keyword,
                        count=jobs_per_fetch
                    )
                    if raw_results is None:
                        log.warning(f"Auth still failing for {keyword} after refresh; skipping for now.")
                        continue

                if not raw_results:
                    log.info(f"No new jobs found for {keyword}")
                    continue

                new_count = 0
                for raw_job in raw_results:
                    job_id = raw_job.get('id')
                    if self.db.is_new_job(job_id, keyword):
                        # DUAL-QUERY Logic (Phase 2, Page 15): Fetch full details if new
                        ciphertext = raw_job.get('jobTile', {}).get('job', {}).get('ciphertext', '')
                        details = {}
                        fetch_details = self.config.get('fetch_details', True)
                        if ciphertext and fetch_details:
                            log.info(f"  [DETAILS] Fetching full details for job: {job_id}")
                            details = await self.scraper.fetch_full_details(ciphertext)
                        
                        # Format job with detail data
                        job = self.scraper.format_job(raw_job, details)
                        
                        # Post to Discord
                        if os.getenv("DISCORD_TOKEN"):
                            await self.discord_bot.post_job(keyword, job)
                        
                        log.info(f"  +++ [NEW] {job['title'][:60]}")
                        
                        # Save to DB
                        self.db.mark_job_seen(
                            job['id'], keyword, job['title'],
                            budget=job['budget'], job_type=job['job_type'],
                            description=job['description'], url=job['url'],
                            posted_time=job['posted']
                        )
                        new_count += 1
                
                log.info(f"✅ {keyword}: {new_count} new jobs processed.")
                total_new_jobs += new_count
                await asyncio.sleep(2) # Small buffer between keywords

            # Jobs are persisted in SQLite via DatabaseManager.
            
            # Periodic health checks: memory (every 5 cycles) and DB cleanup (daily).
            if cycle % 5 == 0:
                memory_status = self.memory_monitor.check()
                if memory_status == 'critical':
                    log.error("CRITICAL memory usage detected. Consider restarting the bot.")
            today = datetime.now().date()
            if self._last_db_cleanup != today:
                self._last_db_cleanup = today
                try:
                    deleted = self.db.cleanup_old_jobs(days=30)
                    if deleted:
                        log.info(f"🧹 DB cleanup removed {deleted} old jobs.")
                except Exception as e:
                    log.warning(f"DB cleanup failed: {e}")
            
            # Wait for next interval
            wait_time = self.config.get('fetch_interval_seconds', 300)
            log.info(f"😴 Cycle {cycle} complete. Waiting {wait_time}s...")
            await asyncio.sleep(wait_time)

    async def stop(self):
        self.running = False
        log.info("🛑 Stopping orchestrator...")
        if self.token_refresher_task:
            self.token_refresher_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.token_refresher_task
        await self.discord_bot.close()
        await self.token_refresher.stop()
        self.db.close()
        await self.scraper.close()

async def async_main():
    orchestrator = UpworkBotOrchestrator()
    stop_event = asyncio.Event()

    def _handle_stop(sig, frame):
        log.info("🛑 Shutdown signal received; stopping...")
        stop_event.set()

    # On Windows, asyncio's default Ctrl+C handling can lead to noisy thread-shutdown traces
    # if the user hits Ctrl+C multiple times. Use an explicit signal handler for a cleaner exit.
    try:
        signal.signal(signal.SIGINT, _handle_stop)
        signal.signal(signal.SIGTERM, _handle_stop)
    except Exception:
        # Some environments may not allow overriding handlers.
        pass

    start_task = asyncio.create_task(orchestrator.start())
    stop_task = asyncio.create_task(stop_event.wait())
    try:
        done, pending = await asyncio.wait(
            {start_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED
        )

        # If the orchestrator exited unexpectedly, surface its exception.
        if start_task in done and not stop_event.is_set():
            exc = start_task.exception()
            if exc:
                log.error(f"Error in main loop: {exc}", exc_info=True)
    finally:
        stop_task.cancel()
        start_task.cancel()
        with suppress(asyncio.CancelledError):
            await start_task
        await orchestrator.stop()

def main():
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        log.info("Scraper stopped by user (Ctrl+C)")
    except Exception as e:
        log.error(f"Fatal error: {e}", exc_info=True)

if __name__ == "__main__":
    main()