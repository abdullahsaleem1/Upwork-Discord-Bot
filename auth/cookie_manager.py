import argparse
import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from seleniumbase import SB

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
COOKIES_FILE = str(PROJECT_ROOT / "upwork_cookies.json")
TOKEN_EXPIRY_HOURS = 12  # Upwork tokens expire in ~12 hours
REFRESH_THRESHOLD_HOURS = 11.5  # Refresh 30 mins before expiry
COOKIE_MAX_AGE_HOURS = 2  # Refresh cookies after 2 hours
MIN_COOKIE_COUNT = 30  # Below this, session is usually incomplete (often leads to 403)


class CookieManager:
    def __init__(self):
        self.cookies_file = COOKIES_FILE
        self.raw_cookies = []
        self.cookies_dict = {}
        self.last_refresh = None
        self.token_issued_at = None  # Track when token was obtained
        self.local_storage_token = None
        self.load_cookies()

    def load_cookies(self):
        """Load cookies from disk."""
        try:
            with open(self.cookies_file, 'r', encoding='utf-8') as f:
                self.raw_cookies = json.load(f)

            # Best-effort mapping for internal lookups (token extraction etc.).
            # NOTE: Do not use this dict for HTTP requests because it loses domain/path.
            self.cookies_dict = self._build_cookie_value_map(self.raw_cookies)
            
            # Set last_refresh based on file mtime.
            if os.path.exists(self.cookies_file):
                mtime = os.path.getmtime(self.cookies_file)
                self.last_refresh = datetime.fromtimestamp(mtime)
            
            logger.info(f"Cookies loaded: {len(self.raw_cookies)}")
            return True
        except FileNotFoundError:
            logger.warning("Cookies file not found")
            return False
        except json.JSONDecodeError as e:
            # File got corrupted/emptied (e.g., process crashed mid-write). Recover gracefully.
            logger.error(f"Cookies file JSON invalid: {e}. Will treat as missing and refresh.")

            try:
                cookie_path = Path(self.cookies_file)
                # If it's empty, just overwrite; otherwise keep a backup for debugging.
                size = cookie_path.stat().st_size if cookie_path.exists() else 0
                if size > 0:
                    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
                    backup_path = cookie_path.with_suffix(cookie_path.suffix + f".corrupt.{ts}")
                    os.replace(cookie_path, backup_path)
                    logger.warning(f"Corrupt cookies file moved to: {backup_path}")

                # Replace with a valid empty JSON to stop repeated JSONDecodeError spam.
                tmp_path = str(cookie_path) + '.tmp'
                with open(tmp_path, 'w', encoding='utf-8') as f:
                    json.dump([], f)
                os.replace(tmp_path, cookie_path)
            except Exception as repair_err:
                logger.warning(f"Failed to repair cookies file: {repair_err}")

            self.raw_cookies = []
            self.cookies_dict = {}
            self.last_refresh = None
            return False

    def _build_cookie_value_map(self, raw_cookies: list[dict]) -> dict:
        """Build a stable name->value map for internal lookups.

        Prefers cookies with path '/' when multiple cookies share a name.
        """
        cookie_map: dict[str, str] = {}
        # Prefer root-path cookies first, then fall back.
        def sort_key(c: dict):
            path = c.get('path') or ''
            # '/' first
            return (0 if path == '/' else 1, len(path))

        for c in sorted(raw_cookies or [], key=sort_key):
            name = c.get('name')
            value = c.get('value')
            if not name or value is None:
                continue
            # Prefer earlier (root-path) entries; only set if missing.
            cookie_map.setdefault(str(name), str(value))
        return cookie_map

    def get_httpx_cookies(self) -> httpx.Cookies:
        """Return an httpx-compatible cookie jar preserving domain/path."""
        jar = httpx.Cookies()
        for c in self.raw_cookies or []:
            name = c.get('name')
            value = c.get('value')
            if not name or value is None:
                continue
            domain = c.get('domain')
            path = c.get('path') or '/'
            try:
                jar.set(str(name), str(value), domain=domain, path=path)
            except Exception:
                # Fall back to no domain/path if a specific cookie is malformed.
                try:
                    jar.set(str(name), str(value))
                except Exception:
                    continue
        return jar

    def get_cookie_header(self) -> str:
        """Return a single Cookie header string (best-effort).

        Note: A raw header cannot represent multiple cookies with the same name
        on different domains/paths, so this is only for parity testing.
        """
        merged: dict[str, str] = {}
        for c in self.raw_cookies or []:
            name = c.get('name')
            value = c.get('value')
            if not name or value is None:
                continue
            name = str(name)
            value = str(value)

            # Never send localStorage-derived token as a cookie.
            if name == 'oauth2_global_js_token':
                continue
            # Re-insert to keep the last-seen value and preserve last-seen order.
            if name in merged:
                del merged[name]
            merged[name] = value

        return '; '.join([f"{k}={v}" for k, v in merged.items()])

    def save_cookies(self, raw_cookies):
        """Persist cookies to disk.

        IMPORTANT: Save the full cookie jar from the browser.
        Filtering down to a handful of cookies often breaks server-side session
        validation and results in 403.
        """
        if not raw_cookies:
            logger.warning("No cookies provided to save_cookies")
            return

        # Keep full cookie list as returned by Selenium.
        self.raw_cookies = raw_cookies
        self.cookies_dict = self._build_cookie_value_map(self.raw_cookies)
        self.last_refresh = datetime.now()
        self.token_issued_at = datetime.now()  # Mark when token was issued

        # Atomic write to avoid corrupt/empty JSON if an exception occurs mid-write.
        tmp_path = f"{self.cookies_file}.tmp"
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(self.raw_cookies, f, indent=2)
        os.replace(tmp_path, self.cookies_file)

        logger.info(f"Cookies saved and token timestamp recorded: {len(self.raw_cookies)} cookies")

    def get_auth_token(self):
        """Return the best available auth token (localStorage token preferred)."""
        return (
            self.local_storage_token or
            self.cookies_dict.get('UniversalSearchNuxt_vt') or
            self.cookies_dict.get('visitor_gql_token') or
            self.cookies_dict.get('visitor_topnav_gql_token') or
            self.cookies_dict.get('asct_vt', '')
        )

    def is_expired(self):
        """Return True if the cookie jar is older than the allowed age."""
        if not self.last_refresh:
            return True
        age = datetime.now() - self.last_refresh
        return age > timedelta(hours=COOKIE_MAX_AGE_HOURS)

    def needs_refresh(self):
        """Return True if cookies/token should be refreshed."""
        if not self.raw_cookies:
            return True
        if not self.get_auth_token():
            return True
        if self.is_expired():
            return True
        if self.is_token_expiring_soon():
            return True
        return False

    def is_token_expiring_soon(self):
        """Return True if the token is close to its expected expiry window."""
        if not self.token_issued_at:
            return False
        age = datetime.now() - self.token_issued_at
        return age > timedelta(hours=REFRESH_THRESHOLD_HOURS)

    def get_token_age_hours(self):
        """Return token age in hours (if known)."""
        if not self.token_issued_at:
            return None
        age = datetime.now() - self.token_issued_at
        return age.total_seconds() / 3600

    def get_token_expiry_in_hours(self):
        """Return remaining token lifetime in hours (if known)."""
        if not self.token_issued_at:
            return None
        age = self.get_token_age_hours()
        if age is None:
            return None
        return max(0, TOKEN_EXPIRY_HOURS - age)

    def refresh(self, notify_callback=None, max_retries=3, headless=True):
        """Refresh cookies and token by driving a browser session.

        Returns: (success: bool, error_msg: str | None)
        """
        logger.info(f"Refreshing cookies via browser {'(headless)' if headless else '(visible)'}...")

        for attempt in range(max_retries):
            try:
                with SB(uc=True, headless=headless) as sb:
                    # Open Upwork home page first.
                    sb.driver.get("https://www.upwork.com")
                    time.sleep(2)

                    # Inject previously saved cookies.
                    for cookie in self.raw_cookies:
                        try:
                            sb.driver.add_cookie({
                                'name': cookie['name'],
                                'value': cookie['value'],
                                'domain': cookie.get('domain') or '.upwork.com',
                                'path': cookie.get('path') or '/',
                            })
                        except:
                            pass

                    # Navigate to Job Search Page
                    sb.driver.get("https://www.upwork.com/nx/search/jobs/?q=python+developer")
                    time.sleep(15)

                    # Read fresh cookies from the browser.
                    new_cookies = sb.driver.get_cookies()
                    # EXTRACT AUTH TOKEN FROM LOCALSTORAGE (Phase 3, Page 17 of Guide)
                    auth_token = sb.driver.execute_script("return localStorage.getItem('oauth2_global_js_token')")
                    
                    if not new_cookies:
                        error_msg = f"No cookies retrieved from browser (attempt {attempt + 1}/{max_retries})"
                        logger.warning(f"❌ {error_msg}")
                        if attempt < max_retries - 1:
                            time.sleep(5)
                        continue
                    
                    new_dict = {c.get('name'): c.get('value') for c in new_cookies if c.get('name')}
                    if auth_token:
                        # Keep localStorage token separate; do not convert it into a cookie.
                        self.local_storage_token = auth_token

                    # Validate that we have a usable token.
                    new_token = (
                        auth_token or
                        new_dict.get('UniversalSearchNuxt_vt') or
                        new_dict.get('visitor_gql_token') or
                        new_dict.get('asct_vt', '')
                    )

                    if new_token and len(new_cookies) >= MIN_COOKIE_COUNT:
                        self.save_cookies(new_cookies)
                        logger.info(f"✅ Auth Refreshed! Cookies: {len(new_cookies)} | Token found: {bool(new_token)}")
                        return (True, None)
                    else:
                        error_msg = (
                            f"Refresh incomplete (attempt {attempt + 1}/{max_retries}) - "
                            f"cookies={len(new_cookies)} token_found={bool(new_token)}"
                        )
                        logger.warning(f"❌ {error_msg}")
                        if attempt < max_retries - 1:
                            time.sleep(5)
                        continue
            
            except Exception as e:
                error_msg = f"Refresh attempt {attempt + 1} failed: {str(e)}"
                logger.error(error_msg)
                if attempt < max_retries - 1:
                    time.sleep(5)
                    continue
                else:
                    return (False, error_msg)
        
        return (False, "All refresh attempts failed")

    def get_age_string(self):
        """Human-readable cookie/token freshness summary."""
        result = "Cookies: "
        if not self.last_refresh:
            result += "Unknown"
        else:
            age = datetime.now() - self.last_refresh
            minutes = int(age.total_seconds() / 60)
            if minutes < 60:
                result += f"{minutes} minutes"
            else:
                hours = minutes // 60
                result += f"{hours} hours {minutes % 60} minutes"
        
        result += " | "
        
        # Add token expiry info
        expiry_hours = self.get_token_expiry_in_hours()
        if expiry_hours is not None:
            if expiry_hours > 1:
                result += f"Token expires in ~{expiry_hours:.1f} hours"
            else:
                result += f"Token expires in ~{int(expiry_hours * 60)} minutes"
        else:
            result += "Token expiry: Unknown"
        
        return result


def _format_dt(dt: datetime | None) -> str:
    if not dt:
        return "N/A"
    return dt.strftime('%Y-%m-%d %H:%M:%S')


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upwork cookies/token utility")
    parser.add_argument('--show', action='store_true', help='Show current cookie/token status')
    parser.add_argument('--refresh', action='store_true', help='Refresh cookies/tokens via browser')
    parser.add_argument('--headless', action='store_true', help='Run refresh in headless mode')
    parser.add_argument('--retries', type=int, default=3, help='Max refresh retries (default: 3)')
    args = parser.parse_args(argv)

    cm = CookieManager()

    if args.refresh:
        ok, err = cm.refresh(max_retries=args.retries, headless=args.headless)
        if not ok:
            print(f"[AUTH] Refresh failed: {err}")
            return 2

    if args.show or (not args.refresh):
        cm.load_cookies()
        token = cm.get_auth_token()
        print("[AUTH] Cookie manager status")
        print(f"  Cookies file: {cm.cookies_file}")
        print(f"  Cookies loaded: {len(cm.raw_cookies or [])}")
        print(f"  Last refresh: {_format_dt(cm.last_refresh)}")
        print(f"  Token present: {bool(token)}")
        age = cm.get_token_age_hours()
        exp = cm.get_token_expiry_in_hours()
        if age is not None:
            print(f"  Token age (h): {age:.2f}")
        if exp is not None:
            print(f"  Token expires in (h): {exp:.2f}")
        print(f"  Summary: {cm.get_age_string()}")

    return 0


def main() -> None:
    raise SystemExit(cli())


if __name__ == '__main__':
    main()