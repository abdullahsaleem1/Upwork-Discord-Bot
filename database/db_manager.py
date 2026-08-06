import threading
import sqlite3
import logging
import os
from datetime import datetime, timedelta
from dotenv import load_dotenv

from utils.text_sanitizer import strip_upwork_highlight_markers

load_dotenv()
logger = logging.getLogger(__name__)

DB_FILE = 'upwork_jobs.db'


class DatabaseManager:
    def __init__(self):
        self.db_file = os.getenv('DB_FILE', DB_FILE)
        self.connection = None
        self.db_lock = threading.Lock()  # Thread-safety lock
        self._connect()
        self._create_tables()

    def _connect(self):
        try:
            self.connection = sqlite3.connect(self.db_file, check_same_thread=False)
            self.connection.row_factory = sqlite3.Row
            # Enable WAL mode for concurrent read access.
            self.connection.execute("PRAGMA journal_mode=WAL;")
            logger.info(f"SQLite database connected: {self.db_file} (WAL mode enabled)")
        except sqlite3.Error as e:
            logger.error(f"DB connection error: {e}")
            raise

    def _get_cursor(self):
        try:
            if self.connection is None:
                self._connect()
            return self.connection.cursor()
        except sqlite3.Error:
            self._connect()
            return self.connection.cursor()

    def _create_tables(self):
        try:
            cursor = self._get_cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS seen_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    url_source TEXT NOT NULL,
                    title TEXT DEFAULT '',
                    budget TEXT DEFAULT '',
                    job_type TEXT DEFAULT '',
                    description TEXT DEFAULT '',
                    url TEXT DEFAULT '',
                    posted_time TEXT DEFAULT '',
                    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(job_id, url_source)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS tracked_keywords (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    keyword TEXT NOT NULL UNIQUE,
                    channel_id INTEGER NOT NULL,
                    label TEXT,
                    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    is_active INTEGER DEFAULT 1
                )
            """)
            self.connection.commit()
            cursor.close()
            logger.info("Tables created/verified")
            self._migrate_schema()
        except sqlite3.Error as e:
            logger.error(f"Table error: {e}")
            raise

    def is_new_job(self, job_id: str, url_source: str) -> bool:
        # Parameter validation to prevent bad-parameter errors.
        if not job_id or not isinstance(job_id, str):
            logger.debug(f"[DB] Invalid job_id parameter: {job_id}")
            return False

        if not url_source or not isinstance(url_source, str):
            logger.debug(f"[DB] Invalid url_source parameter: {url_source}")
            return False

        # Thread-safe database access.
        with self.db_lock:
            try:
                cursor = self._get_cursor()
                cursor.execute(
                    "SELECT id FROM seen_jobs WHERE job_id = ? AND url_source = ?",
                    (str(job_id).strip(), str(url_source).strip())
                )
                result = cursor.fetchone()
                cursor.close()
                return result is None
            except sqlite3.Error as e:
                logger.error(f"is_new_job error: {e}")
                return False

    def _migrate_schema(self):
        """Add new columns to existing database if they don't exist"""
        with self.db_lock:  # Thread-safe schema migration
            try:
                cursor = self._get_cursor()

                # Check if columns exist
                cursor.execute("PRAGMA table_info(seen_jobs)")
                columns = {row[1] for row in cursor.fetchall()}

                new_columns = {
                    'budget': 'TEXT DEFAULT \'\'',
                    'job_type': 'TEXT DEFAULT \'\'',
                    'description': 'TEXT DEFAULT \'\'',
                    'url': 'TEXT DEFAULT \'\'',
                    'posted_time': 'TEXT DEFAULT \'\''
                }

                for col_name, col_def in new_columns.items():
                    if col_name not in columns:
                        try:
                            cursor.execute(f"ALTER TABLE seen_jobs ADD COLUMN {col_name} {col_def}")
                            logger.info(f"Migration: Added column '{col_name}' to seen_jobs table")
                        except sqlite3.Error as e:
                            if "duplicate column name" not in str(e):
                                logger.warning(f"Column {col_name} might already exist: {e}")

                self.connection.commit()
                cursor.close()
            except sqlite3.Error as e:
                logger.warning(f"Migration check failed (may be OK): {e}")

    def mark_job_seen(self, job_id: str, url_source: str, title: str = "",
                      budget: str = "", job_type: str = "", description: str = "",
                      url: str = "", posted_time: str = ""):
        # Parameter validation.
        if not job_id or not isinstance(job_id, str):
            logger.debug(f"[DB] Skipped mark_job_seen - invalid job_id: {job_id}")
            return False

        # Thread-safe database access.
        with self.db_lock:
            try:
                title_clean = strip_upwork_highlight_markers(title)
                description_clean = strip_upwork_highlight_markers(description)

                cursor = self._get_cursor()
                cursor.execute(
                    """INSERT OR IGNORE INTO seen_jobs
                       (job_id, url_source, title, budget, job_type, description, url, posted_time)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(job_id).strip(), str(url_source).strip(), str(title_clean)[:500],
                     str(budget)[:200], str(job_type)[:100], str(description_clean)[:2000],
                     str(url)[:500], str(posted_time)[:100])
                )
                self.connection.commit()
                cursor.close()
                logger.info(f"Job saved: {title_clean[:40]}")
                return True
            except sqlite3.Error as e:
                logger.error(f"mark_job_seen error: {e}")
                return False

    def get_seen_jobs_count(self) -> int:
        with self.db_lock:  # Thread-safe read
            try:
                cursor = self._get_cursor()
                cursor.execute("SELECT COUNT(*) as total FROM seen_jobs")
                result = cursor.fetchone()
                cursor.close()
                return result['total'] if result else 0
            except sqlite3.Error as e:
                logger.error(f"Count error: {e}")
                return 0

    def get_recent_jobs(self, limit: int = 10) -> list:
        with self.db_lock:  # Thread-safe read
            try:
                cursor = self._get_cursor()
                cursor.execute(
                    """SELECT job_id, url_source, title, budget, job_type, description, url, posted_time, first_seen
                       FROM seen_jobs ORDER BY first_seen DESC LIMIT ?""",
                    (limit,)
                )
                result = cursor.fetchall()
                cursor.close()
                return result
            except sqlite3.Error as e:
                logger.error(f"Recent jobs error: {e}")
                return []

    def cleanup_old_jobs(self, days: int = 30) -> int:
        """Delete jobs older than the given number of days."""
        with self.db_lock:  # Thread-safe write
            try:
                cursor = self._get_cursor()
                cutoff_date = datetime.now() - timedelta(days=days)
                cursor.execute(
                    """DELETE FROM seen_jobs
                       WHERE first_seen < ?""",
                    (cutoff_date.isoformat(),)
                )
                deleted = cursor.rowcount
                self.connection.commit()
                cursor.close()
                if deleted > 0:
                    logger.info(f"Cleanup: deleted {deleted} old jobs (older than {days} days)")
                return deleted
            except sqlite3.Error as e:
                logger.error(f"Cleanup error: {e}")
                return 0

    def clear_seen_jobs(self) -> int:
        """Delete all rows from seen_jobs so previously fetched jobs can be re-posted."""
        with self.db_lock:
            try:
                cursor = self._get_cursor()
                cursor.execute("DELETE FROM seen_jobs")
                deleted = cursor.rowcount
                self.connection.commit()
                cursor.close()
                logger.info(f"[DB] Cleared {deleted} seen jobs")
                return deleted
            except sqlite3.Error as e:
                logger.error(f"clear_seen_jobs error: {e}")
                return 0

    def close(self):
        if self.connection:
            self.connection.close()
            logger.info("Database connection closed")


async def _seed_current_seen(count: int) -> int:
    """Mark currently-live Upwork search results as already seen (no Discord posts).

    Use this once after a DB reset (or first deploy) so the bot doesn't re-post every
    currently-live listing as 'new' on its first run.
    """
    import json
    from pathlib import Path

    from auth.cookie_manager import CookieManager
    from scraper.upwork_scraper import UpworkScraper

    config_path = Path(__file__).resolve().parents[1] / 'config.json'
    config = json.loads(config_path.read_text(encoding='utf-8'))

    db = DatabaseManager()
    cm = CookieManager()
    scraper = UpworkScraper(cm)
    total = 0
    try:
        for q in config.get('search_queries', []) or []:
            if not isinstance(q, dict):
                continue
            kw = q.get('keyword')
            if not kw:
                continue
            results = await scraper.fetch_jobs(search_query=kw, count=count)
            if not results:
                print(f"[SEED] {kw}: no results or auth issue (got {results!r})")
                continue
            for r in results:
                job_id = r.get('id')
                title = r.get('title', '')
                if job_id:
                    db.mark_job_seen(str(job_id), kw, title)
                    total += 1
            print(f"[SEED] {kw}: marked {len(results)} live jobs as seen")
        print(f"[SEED] Done. {total} jobs seeded into seen_jobs.")
        return 0
    finally:
        await scraper.close()
        db.close()


def cli(argv: list[str] | None = None) -> int:
    import argparse
    import asyncio

    parser = argparse.ArgumentParser(description="Upwork bot database utilities")
    parser.add_argument(
        '--mark-current-seen',
        action='store_true',
        help='Mark currently-live Upwork jobs as seen so they are not re-posted after a DB reset',
    )
    parser.add_argument(
        '--clear',
        action='store_true',
        help='Delete all previously fetched jobs from the database (they will be re-posted)',
    )
    parser.add_argument('--count', type=int, default=50, help='Jobs to fetch per keyword (default: 50)')
    args = parser.parse_args(argv)

    if args.clear:
        db = DatabaseManager()
        try:
            deleted = db.clear_seen_jobs()
            print(f"[DB] Cleared {deleted} previously fetched jobs from seen_jobs.")
            return 0
        finally:
            db.close()

    if args.mark_current_seen:
        return asyncio.run(_seed_current_seen(args.count))

    parser.print_help()
    return 0


if __name__ == '__main__':
    raise SystemExit(cli())