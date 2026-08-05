import json
import logging
import httpx
from urllib.parse import quote_plus
from datetime import datetime, timezone

from utils.text_sanitizer import sanitize_skill_list, strip_upwork_highlight_markers

logger = logging.getLogger(__name__)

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
        self.client = httpx.AsyncClient(timeout=30.0)

    async def fetch_jobs(self, search_query: str, count: int = 10):
        """Fetch jobs for a keyword using Upwork's GraphQL endpoint.

        Design choice: this method returns different "empty" signals so the orchestrator
        can make the right decision without guessing:
        - returns None when auth/session is invalid (caller should trigger refresh)
        - returns [] when the request succeeded but there are no results
        """
        self.cookie_manager.load_cookies() # Ensure freshest cookies
        cookies_jar = self.cookie_manager.get_httpx_cookies()
        auth_token = self.cookie_manager.get_auth_token()

        if not auth_token:
            logger.error("No Authorization token found. Auth refresh required.")
            return None

        if not cookies_jar:
            logger.error("No cookies loaded (empty cookie jar). Auth refresh required.")
            return None

        # Browser-like headers (based on DevTools). Keep maintainable: send the essentials.
        headers = {
            "accept": "*/*",
            "accept-language": "en-GB,en-US;q=0.9,en;q=0.8",
            "Authorization": f"Bearer {auth_token}",
            "cache-control": "no-cache",
            "content-type": "application/json",
            "origin": "https://www.upwork.com",
            "pragma": "no-cache",
            "priority": "u=1, i",
            "referer": f"https://www.upwork.com/nx/search/jobs/?nbs=1&q={quote_plus(search_query)}&page=1",
            "sec-ch-ua": '"Google Chrome";v="147", "Not.A/Brand";v="8", "Chromium";v="147"',
            "sec-ch-ua-arch": '"x86"',
            "sec-ch-ua-bitness": '"64"',
            "sec-ch-ua-full-version": '"147.0.7727.56"',
            "sec-ch-ua-full-version-list": '"Google Chrome";v="147.0.7727.56", "Not.A/Brand";v="8.0.0.0", "Chromium";v="147.0.7727.56"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-model": '""',
            "sec-ch-ua-platform": '"Windows"',
            "sec-ch-ua-platform-version": '"19.0.0"',
            "sec-ch-viewport-width": "756",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36",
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

        except Exception as e:
            logger.error(f"HTTP Fetch failed for {search_query}: {e}")
            return []

    async def fetch_full_details(self, ciphertext: str):
        """
        Second query for full details as hinted on Page 15.
        """
        auth_token = self.cookie_manager.get_auth_token()
        headers = {
            "Authorization": f"Bearer {auth_token}",
            "Content-Type": "application/json",
            "X-Upwork-Accept-Language": "en-US",
        }
        
        payload = {
            "query": DETAILS_QUERY,
            "variables": {"ciphertext": ciphertext}
        }

        try:
            response = await self.client.post(
                "https://www.upwork.com/api/graphql/v1?alias=visitorJobDetails",
                headers=headers,
                json=payload
            )
            response.raise_for_status()
            return response.json().get('data', {}).get('jobDetailsV2', {}).get('job', {})
        except Exception as e:
            logger.warning(f"Failed to fetch job details for {ciphertext}: {e}")
            return {}

    def format_job(self, job_raw: dict, details_raw: dict = None) -> dict:
        """
        Combines search data and details data into a clean Discord-ready format.
        """
        job_tile_job = job_raw.get('jobTile', {}).get('job', {})
        job_type = job_tile_job.get('jobType', 'N/A')
        ciphertext = job_tile_job.get('ciphertext', '')
        
        # Merge detail data if provided
        client = details_raw.get('client', {}) if details_raw else {}
        
        # Budget logic
        budget = "N/A"
        if job_type == 'HOURLY':
            min_b = job_tile_job.get('hourlyBudgetMin')
            max_b = job_tile_job.get('hourlyBudgetMax')
            budget = f"${min_b}-${max_b}/hr" if min_b and max_b else f"Up to ${max_b}/hr" if max_b else "Hourly"
        else:
            amt = job_tile_job.get('fixedPriceAmount', {}).get('amount')
            budget = f"${amt}" if amt else "Fixed Price"

        title = strip_upwork_highlight_markers(job_raw.get('title', 'No Title'))
        description_raw = details_raw.get('description', job_raw.get('description', '')) if details_raw else job_raw.get('description', '')
        description = strip_upwork_highlight_markers(description_raw)

        return {
            'id': job_raw.get('id', ''),
            'title': title,
            'description': description,
            'budget': budget,
            'level': job_raw.get('experienceLevel', 'Not Specified'),
            'skills': sanitize_skill_list(
                (s.get('prefLabel', '') for s in (job_raw.get('ontologySkills', []) or []) if isinstance(s, dict)),
            ),
            'url': f"https://www.upwork.com/jobs/~{ciphertext}" if ciphertext else "",
            'job_type': job_type,
            'posted': self._time_ago(job_tile_job.get('publishTime')),
            'client': {
                'payment_verified': "✅ Verified" if client.get('paymentVerificationStatus') == 'VERIFIED' else "❌ Unverified",
                'location': client.get('location', {}).get('country', 'Unknown'),
                'total_spent': f"${client.get('totalSpent', 0):,}",
                'total_hires': client.get('totalHires', 0),
                'jobs_posted': client.get('jobsPosted', 0),
                'hire_rate': f"{client.get('hireRate', 0)}%"
            },
            'duration': details_raw.get('projectDuration', {}).get('label', 'N/A') if details_raw else "N/A",
            'proposals': details_raw.get('proposals', {}).get('tier', 'N/A') if details_raw else "N/A"
        }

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
        await self.client.aclose()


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
    args = parser.parse_args(argv)
    return asyncio.run(_cli_fetch(args.keyword, args.count))


if __name__ == '__main__':
    raise SystemExit(cli())