import argparse
import http.cookiejar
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

# Persistent Chrome profile so a manual Upwork login survives restarts and can be
# refreshed headlessly in the background without the user logging in again.
PROFILE_DIR = str(PROJECT_ROOT / ".chrome_profile")
AUTH_STATUS_FILE = str(PROJECT_ROOT / "upwork_auth_status.json")


class CookieManager:
    def __init__(self, refresh_threshold_hours: float | None = None):
        self.cookies_file = COOKIES_FILE
        self.profile_dir = PROFILE_DIR
        self.raw_cookies = []
        self.cookies_dict = {}
        self.last_refresh = None
        self.token_issued_at = None  # Track when token was obtained
        self.local_storage_token = None
        self.is_authenticated = False  # True when the session has full (logged-in) scope
        self._refresh_threshold_hours = (
            refresh_threshold_hours if refresh_threshold_hours else REFRESH_THRESHOLD_HOURS
        )
        self.load_cookies()
        self._load_auth_status()

    def set_refresh_threshold_hours(self, hours: float) -> None:
        """Override the proactive-refresh threshold (from config.json)."""
        self._refresh_threshold_hours = max(1.0, float(hours))

    def _load_auth_status(self) -> None:
        """Restore the last known logged-in state and localStorage token (best-effort)."""
        try:
            with open(AUTH_STATUS_FILE, 'r', encoding='utf-8') as f:
                status = json.load(f)
            self.is_authenticated = bool(status.get('authenticated', False))
            token = status.get('token')
            if token:
                self.local_storage_token = token
        except Exception:
            pass

    def _save_auth_status(self, authenticated: bool, token: str | None = None) -> None:
        """Persist login state and the localStorage oauth token across restarts."""
        tmp_path = f"{AUTH_STATUS_FILE}.tmp"
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump({
                "authenticated": bool(authenticated),
                "token": token or self.local_storage_token or "",
                "updated_at": datetime.now().isoformat(),
            }, f)
        os.replace(tmp_path, AUTH_STATUS_FILE)
        self.is_authenticated = bool(authenticated)
        if token:
            self.local_storage_token = token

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
                # Persist the token-issue timestamp across restarts using the file
                # mtime: save_cookies() stamps both at the same instant, so the mtime
                # is a good proxy for "when the token was issued".
                if self.token_issued_at is None:
                    self.token_issued_at = self.last_refresh
            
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

    def get_cookiejar(self) -> http.cookiejar.CookieJar:
        """Return a requests/curl_cffi-compatible CookieJar preserving domain/path.

        The old httpx-only jar couldn't be passed to curl_cffi, so the job-details
        request silently sent no cookies (and always got 403). This jar is shared by
        all HTTP requests to Upwork.
        """
        jar = http.cookiejar.CookieJar()
        for c in self.raw_cookies or []:
            name = c.get('name')
            value = c.get('value')
            if not name or value is None:
                continue
            try:
                domain = (c.get('domain') or 'www.upwork.com').lstrip('.')
                path = c.get('path') or '/'
                cookie = http.cookiejar.Cookie(
                    version=0,
                    name=str(name),
                    value=str(value),
                    port=None,
                    port_specified=False,
                    domain=domain,
                    domain_specified=bool(c.get('domain')),
                    domain_initial_dot=bool(c.get('domain', '').startswith('.')),
                    path=path,
                    path_specified=True,
                    secure=bool(c.get('secure')),
                    expires=None,
                    discard=True,
                    comment=None,
                    comment_url=None,
                    rest={'HttpOnly': bool(c.get('httpOnly'))},
                    rfc2109=False,
                )
                jar.set_cookie(cookie)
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
        """Return the best available auth token.

        Upwork's search GraphQL alias is authenticated with the
        'UniversalSearchNuxt_vt' cookie token for visitor sessions. The localStorage
        oauth token is used by other aliases (e.g. job details, only when logged in)
        and frequently returns 401 for search, so it is a fallback here.
        """
        return (
            self.cookies_dict.get('UniversalSearchNuxt_vt') or
            self.cookies_dict.get('visitor_gql_token') or
            self.cookies_dict.get('visitor_topnav_gql_token') or
            self.local_storage_token or
            self.cookies_dict.get('asct_vt', '')
        )

    @staticmethod
    def _detect_login_state(driver) -> bool:
        """Quick first-pass check that the browser is not parked on a login wall.

        Upwork redirects logged-out visitors away from work pages to a login or
        account-security page, so the URL is a fast (but not sufficient) signal.
        """
        try:
            url = (driver.current_url or "").lower()
            for blocked in ("/login", "account-security", "abuse_google", "password-recovery", "signup"):
                if blocked in url:
                    return False
            return True
        except Exception:
            return False

    @staticmethod
    def _read_local_storage_token(driver) -> str:
        """Read an oauth token from the page's localStorage (any likely key)."""
        try:
            result = driver.execute_script("""
                var candidates = [
                    'oauth2_global_js_token',
                    'x-oauth2_global_js_token',
                    'oauth2_js_token',
                    'session_token'
                ];
                for (var i = 0; i < candidates.length; i++) {
                    var v = localStorage.getItem(candidates[i]);
                    if (v && v.length > 20) { return v; }
                }
                for (var i = 0; i < localStorage.length; i++) {
                    var k = localStorage.key(i);
                    if (k && k.toLowerCase().indexOf('token') !== -1) {
                        var v = localStorage.getItem(k);
                        if (v && v.length > 20) { return v; }
                    }
                }
                return '';
            """)
            return str(result or '').strip()
        except Exception:
            return ""

    @staticmethod
    def _verify_authenticated(driver) -> bool:
        """Definitively check the session token has full (logged-in) oauth2 scope.

        Job details (description, client info, proposals) are gated behind a
        logged-in scope. We call the details GraphQL endpoint from inside the
        browser; a visitor token gets a "permissions/scopes" error, a logged-in
        token does not. This is the authoritative signal used by --login and the
        background refresh.
        """
        try:
            token = CookieManager._read_local_storage_token(driver)
            if not token:
                return False
            result = driver.execute_script("""
                var token = arguments[0];
                var xhr = new XMLHttpRequest();
                xhr.open('POST', '/api/graphql/v1?alias=visitorJobDetails', false);
                xhr.setRequestHeader('Content-Type', 'application/json');
                xhr.setRequestHeader('Authorization', 'Bearer ' + token);
                xhr.send(JSON.stringify({
                    query: 'query VisitorJobDetails($ciphertext: String!) { jobDetailsV2(ciphertext: $ciphertext) { job { id } } }',
                    variables: {ciphertext: '~022084279516251379917'}
                }));
                return xhr.status + '|' + xhr.responseText;
            """, token)
            if not result:
                return False
            status, _, body = result.partition('|')
            if str(status).strip() != '200':
                return False
            return 'permissions/scopes' not in body
        except Exception:
            return False

    @staticmethod
    def _enter_pressed() -> bool:
        """Non-blocking check for an Enter keypress (used as a manual "I'm done" signal)."""
        if os.name == 'nt':
            try:
                import msvcrt
                if msvcrt.kbhit():
                    key = msvcrt.getch()
                    if key in (b'\r', b'\n'):
                        return True
            except Exception:
                pass
        return False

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
        return age > timedelta(hours=self._refresh_threshold_hours)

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

        Uses a persistent Chrome profile so a previous manual login keeps working
        across restarts and refreshes. Detects whether the resulting session is
        logged-in (full details scope) or visitor, and persists that status.

        Returns: (success: bool, error_msg: str | None)
        """
        logger.info(f"Refreshing cookies via browser {'(headless)' if headless else '(visible)'}...")
        os.makedirs(self.profile_dir, exist_ok=True)

        for attempt in range(max_retries):
            try:
                with SB(uc=True, headless=headless, user_data_dir=self.profile_dir) as sb:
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
                    auth_token = self._read_local_storage_token(sb.driver)
                    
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

                    # Determine whether the session has full (logged-in) scope.
                    authenticated = self._verify_authenticated(sb.driver)

                    if new_token and len(new_cookies) >= MIN_COOKIE_COUNT:
                        self.save_cookies(new_cookies)
                        self._save_auth_status(authenticated, auth_token)
                        logger.info(
                            f"✅ Auth Refreshed! Cookies: {len(new_cookies)} | Token found: {bool(new_token)} "
                            f"| Logged-in (full job details): {authenticated}"
                        )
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

    def login(self, timeout_seconds: int = 600) -> bool:
        """Open a visible browser and wait for the user to log in to Upwork.

        IMPORTANT: the login must happen in the NEW browser window that this
        command opens (it has its own isolated profile). Logging into your normal
        Chrome does NOT apply here.

        The session is stored in a persistent Chrome profile and the cookies/token
        are saved, so the background refresher can keep it alive without the user
        logging in again.
        """
        os.makedirs(self.profile_dir, exist_ok=True)
        logger.info("Opening visible browser for manual Upwork login...")
        try:
            with SB(uc=True, headless=False, user_data_dir=self.profile_dir) as sb:
                sb.driver.get("https://www.upwork.com")
                time.sleep(3)

                # Inject previously saved cookies so the session stays warm.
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

                # Work page - logged-out visitors get redirected to a login page.
                sb.driver.get("https://www.upwork.com/nx/find-work/")

                print("=" * 70)
                print("LOG IN TO UPWORK IN THE NEW BROWSER WINDOW THAT OPENED.")
                print("(Your normal Chrome login does not apply - this bot uses")
                print(" its own isolated browser profile.)")
                print()
                print("After you finish logging in, either:")
                print("  - press ENTER here, or")
                print("  - wait for auto-detection.")
                print("=" * 70)

                start = time.time()
                logged_in = False
                last_verify = 0.0
                while time.time() - start < timeout_seconds:
                    try:
                        if self._enter_pressed():
                            print("\n[LOGIN] Enter pressed - capturing session...")
                            logged_in = True
                            break
                        # Auto-detect: off the login wall AND a session token exists.
                        if (self._detect_login_state(sb.driver)
                                and self._read_local_storage_token(sb.driver)):
                            # Definitive scope check, throttled so we don't spam Upwork.
                            if time.time() - last_verify >= 15:
                                last_verify = time.time()
                                if self._verify_authenticated(sb.driver):
                                    logged_in = True
                                    break
                    except Exception:
                        pass
                    elapsed = int(time.time() - start)
                    if elapsed % 30 == 0:
                        print(f"[LOGIN] Still waiting ({elapsed}s)... press ENTER when done logging in.")
                    time.sleep(2)

                if not logged_in:
                    logger.error("Login timeout/not detected. Run again and complete login in the browser window.")
                    return False

                # Capture the authenticated session from the search page, where the
                # SPA has loaded and populated the oauth token in localStorage.
                sb.driver.get("https://www.upwork.com/nx/search/jobs/?q=python+developer")
                time.sleep(15)
                new_cookies = sb.driver.get_cookies()
                auth_token = self._read_local_storage_token(sb.driver)
                if auth_token:
                    self.local_storage_token = auth_token
                if new_cookies:
                    self.save_cookies(new_cookies)

                authenticated = self._verify_authenticated(sb.driver)
                self._save_auth_status(authenticated, auth_token)
                if authenticated:
                    logger.info("✅ Upwork login captured and persisted. Full job details are now available.")
                else:
                    logger.warning(
                        "Session saved, but it appears to be a VISITOR session. "
                        "If you logged in, please re-run: python -m auth.cookie_manager --login "
                        "and make sure you complete the login in the new browser window."
                    )
                return True
        except Exception as e:
            logger.error(f"Login failed: {e}")
            return False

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
    parser.add_argument('--login', action='store_true',
                        help='Open a visible browser to log in once; session persists across restarts')
    parser.add_argument('--headless', action='store_true', help='Run refresh in headless mode')
    parser.add_argument('--retries', type=int, default=3, help='Max refresh retries (default: 3)')
    args = parser.parse_args(argv)

    cm = CookieManager()

    if args.login:
        if cm.login():
            print("[AUTH] Login saved. Run the bot now - full job details will be posted.")
            return 0
        print("[AUTH] Login not detected. Complete the login in the browser window and re-run.")
        return 2

    if args.refresh:
        ok, err = cm.refresh(max_retries=args.retries, headless=args.headless)
        if not ok:
            print(f"[AUTH] Refresh failed: {err}")
            return 2

    if args.show or (not args.refresh and not args.login):
        cm.load_cookies()
        token = cm.get_auth_token()
        print("[AUTH] Cookie manager status")
        print(f"  Cookies file: {cm.cookies_file}")
        print(f"  Persistent profile: {cm.profile_dir}")
        print(f"  Cookies loaded: {len(cm.raw_cookies or [])}")
        print(f"  Last refresh: {_format_dt(cm.last_refresh)}")
        print(f"  Token present: {bool(token)}")
        print(f"  Logged-in (full job details): {'YES' if cm.is_authenticated else 'NO (visitor session)'}")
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