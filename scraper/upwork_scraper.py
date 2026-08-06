import asyncio
import json
import logging
from urllib.parse import quote_plus
from datetime import datetime, timezone

from curl_cffi import requests as cr
from curl_cffi.requests.exceptions import ConnectionError, RequestException, Timeout

from utils.text_sanitizer import sanitize_skill_list, strip_upwork_highlight_markers

logger = logging.getLogger(__name__)

# Set once when we learn the session can't fetch job details (logged-in oauth2 scope required).
_DETAILS_SCOPE_WARNED = False

# GraphQL query as captured from DevTools (page-1 request) - requestVariables variant
SEARCH_QUERY = """
query VisitorJobSearch($requestVariables: VisitorJobSearchV1Request!) {
    search {
        universalSearchNuxt {
            visitorJobSearchV1(request: $requestVariables) {
                paging {
                    total
                    offset
                    count
                }

                facets {
                    jobType {
                        key
                        value
                    }
                    workload {
                        key
                        value
                    }
                    clientHires {
                        key
                        value
                    }
                    durationV3 {
                        key
                        value
                    }
                    amount {
                        key
                        value
                    }
                    contractorTier {
                        key
                        value
                    }
                    contractToHire {
                        key
                        value
                    }
                }

                results {
                    id
                    title
                    description
                    relevanceEncoded
                    ontologySkills {
                        uid
                        parentSkillUid
                        prefLabel
                        prettyName: prefLabel
                        freeText
                        highlighted
                    }

                    jobTile {
                        job {
                            id
                            ciphertext: cipherText
                            jobType
                            weeklyRetainerBudget
                            hourlyBudgetMax
                            hourlyBudgetMin
                            hourlyEngagementType
                            contractorTier
                            sourcingTimestamp
                            createTime
                            publishTime

                            hourlyEngagementDuration {
                                rid
                                label
                                weeks
                                mtime
                                ctime
                            }
                            fixedPriceAmount {
                                isoCurrencyCode
                                amount
                            }
                            fixedPriceEngagementDuration {
                                id
                                rid
                                label
                                weeks
                                ctime
                                mtime
                            }
                        }
                    }
                }
            }
        }
    }
}
"""

# Second request for full job details as per Page 15 hint
DETAILS_QUERY = """
query VisitorJobDetails($ciphertext: String!) {
  jobDetailsV2(ciphertext: $ciphertext) {
    job {
      description
      client {
        location { country }
        totalSpent
        totalHires
        jobsPosted
        hireRate
        memberSince
        paymentVerificationStatus
      }
      projectDuration { label }
      experienceLevel
      type
      proposals { tier }
    }
  }
}
"""

class UpworkScraper:
    def __init__(self, cookie_manager):
        self.cookie_manager = cookie_manager
        # curl_cffi impersonates a real Chrome (TLS/JA3 + header fingerprint). A plain
        # httpx client exposes a different TLS fingerprint than the browser that generated
        # our cookies/cf_clearance, which is what caused the 403s even with fresh cookies.
        self.client = cr.AsyncSession(impersonate="chrome", timeout=30.0)

    async def fetch_jobs(self, search_query: str, count: int = 10):
        """Fetch jobs for a keyword using Upwork's GraphQL endpoint.

        Design choice: this method returns different "empty" signals so the orchestrator
        can make the right decision without guessing:
        - returns None when auth/session is invalid (caller should trigger refresh)
        - returns [] when the request succeeded but there are no results
        """
        self.cookie_manager.load_cookies() # Ensure freshest cookies
        cookies_jar = self.cookie_manager.get_cookiejar()
        auth_token = self.cookie_manager.get_auth_token()

        if not auth_token:
            logger.error("No Authorization token found. Auth refresh required.")
            return None

        if not self.cookie_manager.raw_cookies:
            logger.error("No cookies loaded (empty cookie jar). Auth refresh required.")
            return None

        # Browser-like headers. User-Agent / sec-ch-ua / sec-fetch-* are supplied by
        # curl_cffi's Chrome impersonation so they always match the TLS fingerprint.
        headers = {
            "accept": "*/*",
            "accept-language": "en-GB,en-US;q=0.9,en;q=0.8",
            "Authorization": f"Bearer {auth_token}",
            "content-type": "application/json",
            "origin": "https://www.upwork.com",
            "referer": f"https://www.upwork.com/nx/search/jobs/?nbs=1&q={quote_plus(search_query)}&page=1",
            "x-upwork-accept-language": "en-US",
        }

        # Variables structure as captured from DevTools
        payload = {
            "query": SEARCH_QUERY,
            "variables": {
                "requestVariables": {
                    "userQuery": search_query,
                    "sort": "relevance+desc",
                    "highlight": True,
                    "paging": {"offset": 0, "count": count},
                }
            }
        }

        attempts = 3
        for attempt in range(attempts):
            try:
                response = await self.client.post(
                    "https://www.upwork.com/api/graphql/v1?alias=visitorJobSearch",
                    headers=headers,
                    cookies=cookies_jar,
                    json=payload
                )

                if response.status_code == 401:
                    logger.warning("401 Unauthorized - Auth token expired.")
                    return None

                if response.status_code == 403:
                    logger.warning("403 Forbidden - session/cookies rejected.")
                    return None

                response.raise_for_status()
                data = response.json()

                if 'errors' in data:
                    # Handle common ValidationError
                    error_msg = data['errors'][0].get('message', 'Unknown GraphQL error')
                    logger.error(f"GraphQL Error: {error_msg}")
                    return []

                results = (
                    data.get('data', {})
                    .get('search', {})
                    .get('universalSearchNuxt', {})
                    .get('visitorJobSearchV1', {})
                    .get('results', [])
                )
                return results

            except (RequestException, ConnectionError, Timeout) as e:
                # Transient network/TLS failure: retry with a short backoff.
                logger.error(
                    f"HTTP Fetch failed for {search_query} (attempt {attempt + 1}/{attempts}): {e}"
                )
                if attempt < attempts - 1:
                    await asyncio.sleep(1.5 * (attempt + 1))
                else:
                    return []
            except Exception as e:
                logger.error(f"HTTP Fetch failed for {search_query}: {e}")
                return []

    async def fetch_full_details(self, ciphertext: str):
        """
        Second query for full details as hinted on Page 15.
        """
        self.cookie_manager.load_cookies()
        auth_token = self.cookie_manager.get_auth_token()
        cookies_jar = self.cookie_manager.get_cookiejar()

        headers = {
            "accept": "*/*",
            "accept-language": "en-GB,en-US;q=0.9,en;q=0.8",
            "Authorization": f"Bearer {auth_token}",
            "content-type": "application/json",
            "origin": "https://www.upwork.com",
            "referer": f"https://www.upwork.com/jobs/{ciphertext}",
            "x-upwork-accept-language": "en-US",
        }

        payload = {
            "query": DETAILS_QUERY,
            "variables": {"ciphertext": ciphertext}
        }

        try:
            response = await self.client.post(
                "https://www.upwork.com/api/graphql/v1?alias=visitorJobDetails",
                headers=headers,
                cookies=cookies_jar,
                json=payload
            )

            if response.status_code in (401, 403):
                logger.warning(f"Job details request rejected ({response.status_code}) for {ciphertext}")
                return {}

            response.raise_for_status()
            data = response.json()

            if 'errors' in data:
                global _DETAILS_SCOPE_WARNED
                error_msg = data['errors'][0].get('message', 'Unknown GraphQL error')
                if 'permissions/scopes' in error_msg:
                    if not _DETAILS_SCOPE_WARNED:
                        _DETAILS_SCOPE_WARNED = True
                        logger.warning(
                            "Upwork job details require a logged-in session (oauth2 scope). "
                            "Posting with search snippet only. To enable full details, provide "
                            "a logged-in token and set \"fetch_details\": true in config.json."
                        )
                else:
                    logger.error(f"GraphQL Error (details {ciphertext}): {error_msg}")
                return {}

            return data.get('data', {}).get('jobDetailsV2', {}).get('job', {})
        except (RequestException, ConnectionError, Timeout) as e:
            logger.warning(f"Failed to fetch job details for {ciphertext}: {e}")
            return {}
        except Exception as e:
            logger.warning(f"Failed to fetch job details for {ciphertext}: {e}")
            return {}

    CONTRACTOR_TIER_LABELS = {
        'ENTRY': 'Entry Level',
        'ENTRY_LEVEL': 'Entry Level',
        'EntryLevel': 'Entry Level',
        'INTERMEDIATE': 'Intermediate',
        'INTERMEDIATE_LEVEL': 'Intermediate',
        'IntermediateLevel': 'Intermediate',
        'EXPERT': 'Expert',
        'EXPERT_LEVEL': 'Expert',
        'ExpertLevel': 'Expert',
    }

    def format_job(self, job_raw: dict, details_raw: dict = None) -> dict:
        """
        Combines search data and details data into a clean Discord-ready format.
        """
        job_tile_job = job_raw.get('jobTile', {}).get('job', {})
        job_type = job_tile_job.get('jobType', 'N/A')

        # Upwork already returns the ciphertext with a leading "~" (e.g. "~022081470267088957042").
        # The public job URL is exactly: https://www.upwork.com/jobs/{ciphertext}.
        # Normalize so we never emit a double-tilde (broken) link.
        ciphertext = (job_tile_job.get('ciphertext', '') or '').strip()
        if ciphertext and not ciphertext.startswith('~'):
            ciphertext = f"~{ciphertext}"

        # Merge detail data if provided
        client = (details_raw or {}).get('client', {}) if details_raw else {}

        # Budget logic
        budget = "N/A"
        if job_type == 'HOURLY':
            min_b = job_tile_job.get('hourlyBudgetMin')
            max_b = job_tile_job.get('hourlyBudgetMax')
            budget = f"${min_b}-${max_b}/hr" if min_b and max_b else f"Up to ${max_b}/hr" if max_b else "Hourly"
        else:
            amt = job_tile_job.get('fixedPriceAmount', {}).get('amount')
            budget = f"${amt}" if amt else "Fixed Price"

        # Duration label is present in the search payload. The details request is
        # scope-gated for visitor sessions, so fall back to the search value.
        if job_type == 'HOURLY':
            duration_label = (job_tile_job.get('hourlyEngagementDuration') or {}).get('label')
        else:
            duration_label = (job_tile_job.get('fixedPriceEngagementDuration') or {}).get('label')
        duration = (details_raw.get('projectDuration') or {}).get('label') if details_raw else None
        if not duration:
            duration = duration_label

        # Experience level: details call is scope-gated for visitors, so fall back
        # to the contractorTier that ships with the search results.
        level = (details_raw or {}).get('experienceLevel') if details_raw else None
        if not level:
            level = self.CONTRACTOR_TIER_LABELS.get(job_tile_job.get('contractorTier'), 'Not Specified')

        title = strip_upwork_highlight_markers(job_raw.get('title', 'No Title'))
        description_raw = details_raw.get('description', job_raw.get('description', '')) if details_raw else job_raw.get('description', '')
        description = strip_upwork_highlight_markers(description_raw)

        return {
            'id': job_raw.get('id', ''),
            'title': title,
            'description': description,
            'budget': budget,
            'level': level,
            'skills': sanitize_skill_list(
                (s.get('prefLabel', '') for s in (job_raw.get('ontologySkills', []) or []) if isinstance(s, dict)),
            ),
            'url': f"https://www.upwork.com/jobs/{ciphertext}" if ciphertext else "",
            'job_type': job_type,
            'posted': self._time_ago(job_tile_job.get('publishTime')),
            'client': {
                'payment_verified': "✅ Verified" if client.get('paymentVerificationStatus') == 'VERIFIED' else "❌ Unverified",
                'location': (client.get('location') or {}).get('country', 'Unknown'),
                'total_spent': f"${client.get('totalSpent', 0):,}",
                'total_hires': client.get('totalHires', 0),
                'jobs_posted': client.get('jobsPosted', 0),
                'hire_rate': f"{client.get('hireRate', 0)}%",
                'member_since': client.get('memberSince', 'N/A'),
            },
            'duration': duration or "N/A",
            'proposals': self._extract_proposals((details_raw or {}).get('proposals')) if details_raw else "N/A",
        }

    @staticmethod
    def _extract_proposals(proposals) -> str:
        """Normalize the `proposals` GraphQL field into a display string.

        Upwork has returned this field as an object, a list, or a plain number
        depending on the query version, so handle all three defensively.
        """
        if proposals is None:
            return "N/A"
        if isinstance(proposals, (int, float)):
            return str(int(proposals))
        if isinstance(proposals, list):
            return str(len(proposals))
        if isinstance(proposals, dict):
            tier = proposals.get('tier')
            if isinstance(tier, dict):
                count = tier.get('count')
                if count is not None:
                    return str(count)
                label = tier.get('label')
                if label is not None:
                    return str(label)
            if tier is not None:
                return str(tier)
            count = proposals.get('count')
            if count is not None:
                return str(count)
        return "N/A"

    def _time_ago(self, publish_time_ms) -> str:
        if not publish_time_ms: return "Recently"
        try:
            diff = datetime.now(timezone.utc) - datetime.fromtimestamp(int(publish_time_ms) / 1000, tz=timezone.utc)
            seconds = int(diff.total_seconds())
            if seconds < 60: return f"{seconds}s ago"
            if seconds < 3600: return f"{seconds // 60}m ago"
            if seconds < 86400: return f"{seconds // 3600}h ago"
            return f"{seconds // 86400}d ago"
        except: return "Recently"

    async def close(self):
        await self.client.close()

    async def probe_search(self, search_query: str, count: int = 5):
        """Diagnostic: perform the raw search request and return (status, body_text)."""
        self.cookie_manager.load_cookies()
        auth_token = self.cookie_manager.get_auth_token()
        headers = {
            "accept": "*/*",
            "accept-language": "en-GB,en-US;q=0.9,en;q=0.8",
            "Authorization": f"Bearer {auth_token}",
            "content-type": "application/json",
            "origin": "https://www.upwork.com",
            "referer": f"https://www.upwork.com/nx/search/jobs/?nbs=1&q={quote_plus(search_query)}&page=1",
            "x-upwork-accept-language": "en-US",
        }
        payload = {
            "query": SEARCH_QUERY,
            "variables": {
                "requestVariables": {
                    "userQuery": search_query,
                    "sort": "relevance+desc",
                    "highlight": True,
                    "paging": {"offset": 0, "count": count},
                }
            }
        }
        response = await self.client.post(
            "https://www.upwork.com/api/graphql/v1?alias=visitorJobSearch",
            headers=headers,
            cookies=self.cookie_manager.get_cookiejar(),
            json=payload,
        )
        return response.status_code, response.text

    async def probe_details(self, ciphertext: str):
        """Diagnostic: perform the raw details request and return (status, body_text)."""
        self.cookie_manager.load_cookies()
        auth_token = self.cookie_manager.get_auth_token()
        headers = {
            "accept": "*/*",
            "accept-language": "en-GB,en-US;q=0.9,en;q=0.8",
            "Authorization": f"Bearer {auth_token}",
            "content-type": "application/json",
            "origin": "https://www.upwork.com",
            "referer": f"https://www.upwork.com/jobs/{ciphertext}",
            "x-upwork-accept-language": "en-US",
        }
        payload = {
            "query": DETAILS_QUERY,
            "variables": {"ciphertext": ciphertext},
        }
        response = await self.client.post(
            "https://www.upwork.com/api/graphql/v1?alias=visitorJobDetails",
            headers=headers,
            cookies=self.cookie_manager.get_cookiejar(),
            json=payload,
        )
        return response.status_code, response.text


async def _cli_fetch(keyword: str, count: int) -> int:
    from auth.cookie_manager import CookieManager

    cm = CookieManager()
    scraper = UpworkScraper(cm)
    try:
        results = await scraper.fetch_jobs(search_query=keyword, count=count)
        if results is None:
            print("[SCRAPER] Auth/session issue (got None). Try: python -m auth.cookie_manager --refresh")
            return 2
        print(f"[SCRAPER] Got {len(results)} results for: {keyword}")
        for r in results[: min(len(results), 5)]:
            print("-", r.get('title', ''))
        return 0
    finally:
        await scraper.close()


async def _cli_probe(keyword: str, count: int) -> int:
    """Diagnostic: print raw status + body for the search and details requests."""
    import json as _json

    from auth.cookie_manager import CookieManager

    cm = CookieManager()
    scraper = UpworkScraper(cm)
    try:
        print(f"[PROBE] Search request for: {keyword} (count={count})")
        status, body = await scraper.probe_search(keyword, count)
        print(f"[PROBE] Search status: {status}")
        if status != 200:
            print(body[:3000])
            print("[PROBE] If this is a Cloudflare challenge or a 403, the issue is "
                  "fingerprint/IP blocking rather than the GraphQL query.")
        else:
            try:
                data = _json.loads(body)
                results = (
                    data.get('data', {})
                    .get('search', {})
                    .get('universalSearchNuxt', {})
                    .get('visitorJobSearchV1', {})
                    .get('results', [])
                )
                print(f"[PROBE] Search OK - {len(results)} results")
                ciphertext = ""
                if results:
                    first = results[0].get('jobTile', {}).get('job', {})
                    ciphertext = first.get('ciphertext', '')
                    print(f"[PROBE] First job: {results[0].get('title', '')}")
                    print(f"[PROBE] First job ciphertext: {ciphertext}")
                if ciphertext:
                    dstatus, dbody = await scraper.probe_details(ciphertext)
                    print(f"[PROBE] Details status: {dstatus}")
                    if dstatus != 200:
                        print(dbody[:3000])
                        print("[PROBE] Details request rejected (fingerprint/IP or auth issue).")
                    elif '"errors"' in dbody:
                        print("[PROBE] Details returned a GraphQL error (likely oauth2 scope). "
                              "Full job details require a logged-in Upwork session.")
                        print(dbody[:2000])
                    else:
                        print("[PROBE] Details OK - full description/client data available")
                        print(dbody[:2000])
            except Exception as e:
                print(f"[PROBE] Failed to parse search response: {e}")
                print(body[:3000])
        return 0
    finally:
        await scraper.close()


def cli(argv: list[str] | None = None) -> int:
    import argparse
    import asyncio
    import os
    import sys

    # Allow `python scraper/upwork_scraper.py` from inside scraper/.
    if __name__ == '__main__' and __package__ is None:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    parser = argparse.ArgumentParser(description='Upwork scraper unit runner')
    parser.add_argument('--keyword', required=True, help='Search keyword to fetch')
    parser.add_argument('--count', type=int, default=10, help='Jobs to fetch (default: 10)')
    parser.add_argument('--probe', action='store_true',
                        help='Print raw HTTP status/body for search + details requests (diagnostic)')
    args = parser.parse_args(argv)
    if args.probe:
        return asyncio.run(_cli_probe(args.keyword, args.count))
    return asyncio.run(_cli_fetch(args.keyword, args.count))


if __name__ == '__main__':
    raise SystemExit(cli())