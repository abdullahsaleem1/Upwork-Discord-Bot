import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime

# If executed as a script from inside the auth/ folder, ensure project root
# is on sys.path so `import auth...` works.
if __name__ == '__main__' and __package__ is None:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth.cookie_manager import CookieManager

logger = logging.getLogger(__name__)


class AsyncTokenRefresher:
    """
    Background task that automatically refreshes cookies/tokens.
    - Proactively refreshes before expected expiry
    - Handles auth failures with an immediate refresh + retry
    - Non-blocking: runs in parallel with the job fetcher
    """

    def __init__(self, cookie_manager: CookieManager, check_interval_minutes: int = 5):
        self.cookie_manager = cookie_manager
        self.check_interval = check_interval_minutes * 60  # Convert to seconds
        self.running = False
        self.refresh_in_progress = False
        self.last_refresh_attempt = None
        self.refresh_error_count = 0
        self.max_error_count = 3
        # Prevent multiple browser refreshes back-to-back during a single cycle.
        self.force_refresh_cooldown_seconds = 60

    async def start(self):
        """Start the background refresh loop."""
        self.running = True
        logger.info(f"Token refresher started (check every {self.check_interval} seconds)")
        
        try:
            while self.running:
                try:
                    await self._check_and_refresh_if_needed()
                    await asyncio.sleep(self.check_interval)
                except Exception as e:
                    logger.error(f"Error in token refresh loop: {e}")
                    await asyncio.sleep(30)  # Retry after 30 seconds on error
        except asyncio.CancelledError:
            logger.info("Token refresher cancelled")
        except Exception as e:
            logger.error(f"Fatal error in token refresher: {e}")

    async def _check_and_refresh_if_needed(self):
        """Check token/cookie status and refresh if needed."""
        # Skip if refresh already in progress
        if self.refresh_in_progress:
            logger.debug("Refresh already in progress, skipping check")
            return

        # Check expiry status
        needs_refresh = False
        reason = ""

        if self.cookie_manager.needs_refresh():
            needs_refresh = True
            age_hours = self.cookie_manager.get_token_age_hours()
            if age_hours is None:
                reason = "No token found"
            else:
                reason = f"Token age: {age_hours:.1f}h"
        
        if needs_refresh:
            await self._perform_refresh(reason)

    async def _perform_refresh(self, reason: str = ""):
        """Perform a refresh (runs the blocking browser flow in an executor)."""
        if self.refresh_in_progress:
            logger.warning("Refresh already in progress, skipping")
            return

        self.refresh_in_progress = True
        self.last_refresh_attempt = datetime.now()

        try:
            logger.info(f"[REFRESH] Starting token refresh ({reason})...")
            
            # Run blocking refresh in thread pool to avoid blocking async loop
            loop = asyncio.get_event_loop()
            success, error_msg = await loop.run_in_executor(
                None,
                self._run_refresh_sync,
                3  # max_retries
            )

            if success:
                logger.info(f"[REFRESH] ✅ Token refreshed successfully!")
                self.refresh_error_count = 0
            else:
                self.refresh_error_count += 1
                logger.error(f"[REFRESH] ❌ Refresh failed: {error_msg}")
                
                if self.refresh_error_count >= self.max_error_count:
                    logger.critical(f"[REFRESH] Max errors ({self.max_error_count}) reached!")
                    # Could optionally trigger critical alert here

        except Exception as e:
            self.refresh_error_count += 1
            logger.error(f"[REFRESH] Exception during refresh: {e}")
        
        finally:
            self.refresh_in_progress = False

    def _run_refresh_sync(self, max_retries: int):
        """Wrapper to call the blocking refresh method.

        Runs headless first so the background loop doesn't keep popping browser
        windows. If headless can't establish a full session (common with Cloudflare
        challenges) or the session has degraded to visitor (logged-out), it falls
        back to a single visible run so the user can complete any login/challenge
        manually. The persistent Chrome profile keeps the user logged in across
        refreshes, so this should rarely need a full re-login.
        """
        success, error_msg = self.cookie_manager.refresh(
            notify_callback=None,
            max_retries=max(1, max_retries - 1),
            headless=True,
        )

        # If headless refresh can't obtain a full session, or the session silently
        # degraded to visitor scope, retry once in visible mode so the user can
        # complete any login/challenge. This keeps full job details working.
        if not success or not self.cookie_manager.is_authenticated:
            reason = (
                "cookie jar too small" if not success
                else "session is visitor (not logged in)"
            )
            logger.warning(
                f"[REFRESH] Headless refresh incomplete ({reason}); retrying once in visible mode..."
            )
            return self.cookie_manager.refresh(
                notify_callback=None,
                max_retries=1,
                headless=False,
            )

        return (success, error_msg)

    async def force_refresh(self):
        """
        Force an immediate refresh.
        Used when an auth issue is detected.
        """
        if self.refresh_in_progress:
            logger.warning("[REFRESH] Force refresh requested but refresh already in progress")
            return

        if self.last_refresh_attempt:
            delta = (datetime.now() - self.last_refresh_attempt).total_seconds()
            if delta < self.force_refresh_cooldown_seconds:
                logger.warning(
                    f"[REFRESH] Force refresh skipped (cooldown {self.force_refresh_cooldown_seconds}s, last={int(delta)}s ago)"
                )
                return

        logger.warning("[REFRESH] Force refresh triggered (401 detected)")
        await self._perform_refresh("401 Error - Force refresh")

    async def stop(self):
        """Stop the refresh loop."""
        self.running = False
        logger.info("Token refresher stop signal sent")

    def get_status(self) -> dict:
        """Return current refresher status."""
        return {
            'running': self.running,
            'refresh_in_progress': self.refresh_in_progress,
            'last_refresh_attempt': self.last_refresh_attempt.isoformat() if self.last_refresh_attempt else None,
            'error_count': self.refresh_error_count,
            'token_info': {
                'age_hours': self.cookie_manager.get_token_age_hours(),
                'expiry_in_hours': self.cookie_manager.get_token_expiry_in_hours(),
                'status_string': self.cookie_manager.get_age_string()
            }
        }


async def _run_once(force: bool = False) -> int:
    cm = CookieManager()
    refresher = AsyncTokenRefresher(cm)
    if force:
        await refresher.force_refresh()
    else:
        await refresher._check_and_refresh_if_needed()

    status = refresher.get_status()
    print("[REFRESH] Status")
    print(status)
    return 0


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Token refresher utility")
    parser.add_argument('--once', action='store_true', help='Run one refresh check and exit')
    parser.add_argument('--force', action='store_true', help='Force refresh once and exit')
    args = parser.parse_args(argv)

    if args.once or args.force:
        return asyncio.run(_run_once(force=args.force))

    parser.print_help()
    return 0


if __name__ == '__main__':
    raise SystemExit(cli())
