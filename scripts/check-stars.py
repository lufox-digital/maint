#!/usr/bin/env python3
"""Check for new GitHub stars, forks, and dependents on lufox-digital org repos and notify Matrix."""

import html
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

GITHUB_API = "https://api.github.com"
ORG_NAME = os.environ.get("ORG_NAME", "lufox-digital")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
MATRIX_WEBHOOK_URL = os.environ["MATRIX_WEBHOOK_URL"]
STATE_FILE = Path("state/stars-state.json")
# Event lines inside the collapsed part of the daily digest. The summary line
# always carries the full counts; past this many lines the details end in a
# "+N more" pointer to the run log instead of growing the Matrix event.
MAX_DIGEST_LINES = 50
# Target of the "?" in the digest's first line: what each count means.
HELP_URL = "https://github.com/lufox-digital/maint#event-types"
FEED_URL = "https://github.com/lufox-digital/maint/actions/workflows/star-notifications.yml"

# Reuse connections throughout a scan. Keep authenticated API traffic separate
# from public HTML requests; API credentials remain per-request headers.
_api_session = requests.Session()
_html_session = requests.Session()

# --- Rate-limit backoff ------------------------------------------------------
# A rate limit needs a completely different amount of patience from a flaky
# gateway, so it gets its own attempt count and its own wait schedule. The old
# shared 1+2+4s ladder gave a secondary limit seven seconds to clear, which is
# roughly an order of magnitude short of what GitHub asks for, and it killed two
# scheduled runs (2026-08-08 21:39 and 2026-08-09 21:40 UTC) on a 403 that a
# longer wait would have ridden out.
RATE_LIMIT_MAX_RETRIES = 6
# Floor for a secondary limit that sends neither Retry-After nor an exhausted
# budget header — GitHub's documented advice is "wait at least one minute" and
# back off exponentially, so this doubles per attempt: 60s, 120s, 240s, ...
SECONDARY_RATE_LIMIT_WAIT = 60
# Total seconds this process may spend asleep waiting out rate limits, across
# every request it makes. THE SCHEDULE IS THE OUTER RETRY LOOP: the workflow
# fires once a day, so a run that cannot get through in 10 minutes hands over to
# the next day's run. Nothing is lost by that — new stars are found by comparing
# against the saved state, so the next run reports them, one day late. This
# also bounds the job far below the 6-hour Actions timeout no matter
# how many of the ~280 org repos are still unwalked when the limit hits — a
# per-request budget would not, since one run makes several hundred requests.
RATE_LIMIT_TOTAL_BUDGET = 600
_rate_limit_slept = 0.0

# --- Chronic starvation ------------------------------------------------------
# A deferred give-up (see RateLimitError) ends the run green, which is right for
# an hour whose budget someone else drained. It is wrong for a token that is
# permanently starved: every run would hand over to a successor that hands over
# again, forever green, processing zero repos, with only a ::warning:: nobody
# reads. So consecutive deferrals are counted across runs, and the streak turns
# the run red once it can no longer be explained by a single bad hour.
#
# The number comes from the two cadences involved: the workflow runs once a day
# and the primary budget resets hourly. One deferral can be a single hour that
# someone else drained — the case that must stay green. The second in a row is
# a day later, so many hourly resets have come and gone without giving this
# token enough budget to finish a run: no longer a bad hour, a bad setup.
DEFERRED_GIVEUP_STREAK_KEY = "deferred_giveup_streak"
MAX_CONSECUTIVE_DEFERRALS = 2

# In-memory cache for user details (login -> user info dict)
_user_cache: dict[str, dict] = {}

# Repos whose forks could not be read this run, with the reason. The run goes on
# with the others and reports these at the end.
_unread_forks: dict[str, str] = {}
# Forks unread for at least this share of the active repos fail the run: that is
# a broken setup or an outage, not a single repository. Archived repos are not
# asked and do not count.
UNREAD_FORKS_SHARE = 0.9
# The same for the dependents, over the listed repos with dependents in the saved state.
# A page that suddenly shows none counts as unread, because GitHub can change
# the page in a way that only hides the rows from this script.
UNREAD_DEPENDENTS_SHARE = 0.9
# A listing with less than this share of the repos in the saved state fails the
# run before the scan. Such a listing is a wrong organisation name or an
# incomplete answer, and its run looks like a day without events.
MIN_LISTED_SHARE = 0.5

# --- Request budget ----------------------------------------------------------
# The workflow token has 1,000 API requests an hour, shared by all workflows of
# this repository. With this many or fewer left, the next request waits for the
# hourly reset instead of using up what other workflows still need. A wait
# happens at most once an hour and is not charged to RATE_LIMIT_TOTAL_BUDGET,
# which is for requests GitHub has already refused.
RATE_LIMIT_RESERVE = 50
_resume_at = 0.0


def note_unread_forks(repo_full_name: str, detail: str) -> None:
    """Record that the forks of a repo could not be read."""
    _unread_forks[repo_full_name] = detail
    print(f"Failed to get forks for {repo_full_name}: {detail}")


class DigestNotSentError(Exception):
    """The Matrix digest could not be delivered.

    Raised by main() after the scan, so the seen-stars data is NOT saved and the
    next run detects the same events again and sends them in its own digest.
    """


class NearlyAllUnreadError(Exception):
    """The forks or the dependents of all or nearly all repos could not be read.

    Raised at the end of main(), after the scan has been saved, so what the run
    did read is kept.
    """


class ListingTooSmallError(Exception):
    """The organisation listing holds far fewer repos than the saved state.

    Raised by main() before the scan, so the saved state stays as it is and the
    next run compares with it again.
    """


class AuthError(Exception):
    """The token may not read an endpoint.

    Raised by github_request on a non-rate-limit 401/403. It is FATAL only for
    the prerequisites (no token at all, or the org-repos listing) — without
    those there is no work to do. For the forks of an individual repo it is
    caught by get_forks(), which records that repo and continues, so one
    unreadable repo never aborts the whole run.
    """


class RateLimitError(Exception):
    """GitHub is still rate-limiting us after the retry policy gave up.

    Deliberately NOT an AuthError and NOT a RequestException: a rate limit is
    systemic rather than per-repo, so the per-repo fetchers must not catch it
    and carry on walking the remaining repos — every one of them would hit the
    same wall, and the run would end up reporting a few hundred bogus
    "inaccessible" repos instead of the one real cause. It propagates out of
    main() with a message that names the limit and its reset.

    `deferred_to_next_run` marks the DESIGNED give-up: the primary hourly
    budget is spent and the wait to its documented reset exceeds what is left
    of this run's sleep budget. The schedule is the outer retry loop (see
    RATE_LIMIT_TOTAL_BUDGET), the reset is at most an hour out, and no state
    has been saved yet, so handing over to a successor is the intended
    behaviour — run() turns it into a ::warning:: and exit 0. Every other
    give-up (a secondary limit mid-processing, retries exhausted) stays False
    and turns the run red.
    """

    def __init__(self, message: str, *, deferred_to_next_run: bool = False):
        super().__init__(message)
        self.deferred_to_next_run = deferred_to_next_run


def is_rate_limited(response: requests.Response) -> bool:
    """Distinguish a rate-limit 403 (transient) from a permission 403 (not).

    A primary limit zeroes the budget header. A secondary limit does not, and only
    sometimes sends Retry-After, so the body is the last resort.
    https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api
    """
    if response.headers.get("X-RateLimit-Remaining") == "0":
        return True
    if "Retry-After" in response.headers:
        return True
    return "secondary rate limit" in response.text.lower()


def parse_retry_after(response: requests.Response, default: float) -> float:
    """Retry-After in seconds, falling back to `default` when absent or unusable.

    GitHub documents this header as an integer number of seconds, but the RFC
    also permits an HTTP-date. An unexpected value must not crash the retry loop
    with a ValueError — that would be a worse failure than the one being
    retried — so anything unparseable falls back instead.
    """
    raw = response.headers.get("Retry-After")
    if raw is None:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        print(f"Ignoring unparseable Retry-After header {raw!r}, using {default:.0f}s", flush=True)
        return default


def rate_limit_reset_text(response: requests.Response) -> str:
    """Human-readable reset time from x-ratelimit-reset, for the give-up message."""
    raw = response.headers.get("X-RateLimit-Reset")
    if raw is None:
        return "unknown (no x-ratelimit-reset header)"
    try:
        return datetime.fromtimestamp(float(raw), tz=timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError):
        return f"unparseable ({raw!r})"


def rate_limit_wait(response: requests.Response, attempt: int) -> tuple[float, str]:
    """How long to wait before retrying a rate-limited request, and on what evidence.

    Returns (seconds, reason) so the log line can name the signal it followed.
    Order matters:

    1. Retry-After is GitHub telling us directly, so it always wins.
    2. A zeroed X-RateLimit-Remaining means the PRIMARY hourly budget is spent,
       and X-RateLimit-Reset says exactly when it refills — wait for that rather
       than guess, since no shorter wait can possibly succeed.
    3. Otherwise it is a SECONDARY limit. X-RateLimit-Reset does NOT describe
       one (it still tracks the primary window, often an hour out), so honouring
       it here would over-wait wildly; back off from the one-minute floor.

    A second of slack is added so the retry does not race the reset and earn a
    fresh 403 for arriving a few milliseconds early.
    """
    exponential = SECONDARY_RATE_LIMIT_WAIT * 2 ** attempt
    if "Retry-After" in response.headers:
        return parse_retry_after(response, default=exponential) + 1, "the Retry-After header"
    if response.headers.get("X-RateLimit-Remaining") == "0":
        raw = response.headers.get("X-RateLimit-Reset")
        if raw is not None:
            try:
                until_reset = max(0.0, float(raw) - time.time())
            except ValueError:
                until_reset = None
            if until_reset is not None:
                return until_reset + 1, f"the primary budget resetting at {rate_limit_reset_text(response)}"
    return exponential, f"secondary-limit backoff from a {SECONDARY_RATE_LIMIT_WAIT}s floor"


def wait_for_request_budget() -> None:
    """Wait for the hourly reset if the previous answer left almost no requests."""
    global _resume_at
    wait = _resume_at - time.time()
    _resume_at = 0.0
    if wait <= 0:
        return
    print(f"At most {RATE_LIMIT_RESERVE} API requests left in this hour, waiting {wait:.0f}s for the reset",
          flush=True)
    time.sleep(wait)


def note_request_budget(response: requests.Response) -> None:
    """Remember when to go on if this answer leaves almost no requests."""
    global _resume_at
    try:
        remaining = int(response.headers["X-RateLimit-Remaining"])
        reset = int(response.headers["X-RateLimit-Reset"])
    except (KeyError, ValueError):
        return
    # A few seconds more, because the reset is a whole second on GitHub's clock.
    # Never longer than the hourly window, whatever the header says.
    if remaining <= RATE_LIMIT_RESERVE:
        _resume_at = min(reset + 5, time.time() + 3605)


def spend_rate_limit_budget(seconds: float) -> None:
    """Charge a wait against the process-wide rate-limit budget."""
    global _rate_limit_slept
    _rate_limit_slept += seconds


def describe_rate_limit(url: str, response: requests.Response, attempts: int, why: str) -> str:
    """Explain a rate-limit give-up in terms a run log can be read with.

    The point is that nobody should have to open this file to find out what
    "403 Client Error: Forbidden" meant — the message names the kind of limit,
    the headers it was read from, and when it lifts.
    """
    remaining = response.headers.get("X-RateLimit-Remaining", "?")
    limit = response.headers.get("X-RateLimit-Limit", "?")
    kind = "primary" if remaining == "0" else "secondary"
    return (
        f"GitHub {kind} rate limit still in effect after {attempts} attempt(s) — {why}. "
        f"Last response: HTTP {response.status_code} for {url}; "
        f"x-ratelimit-remaining={remaining}/{limit}, "
        f"Retry-After={response.headers.get('Retry-After', 'absent')}, "
        f"resets at {rate_limit_reset_text(response)}. "
        f"Waited {_rate_limit_slept:.0f}s of the {RATE_LIMIT_TOTAL_BUDGET}s per-run budget."
    )


def github_request(url: str, max_retries: int = 3) -> list | dict:
    """Make authenticated GitHub API request with retry logic for transient errors.

    Rate limits (429, or a 403 that is_rate_limited recognises) are retried on
    their own, far more patient schedule than gateway hiccups: see
    rate_limit_wait() for how long each wait is and RATE_LIMIT_TOTAL_BUDGET for
    the ceiling on all of them. Giving up raises RateLimitError, whose message
    names the limit and its reset rather than a bare "403 Forbidden".
    """
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    results = []
    while url:
        transient_attempt = 0
        rate_limit_attempt = 0
        while True:
            try:
                wait_for_request_budget()
                response = _api_session.get(url, headers=headers, timeout=30)

                # Rate limits first: a 403 that is_rate_limited() recognises is
                # transient and must not fall through to the AuthError branch.
                if response.status_code == 429 or (
                    response.status_code == 403 and is_rate_limited(response)
                ):
                    wait, reason = rate_limit_wait(response, rate_limit_attempt)
                    budget_left = RATE_LIMIT_TOTAL_BUDGET - _rate_limit_slept
                    if rate_limit_attempt >= RATE_LIMIT_MAX_RETRIES:
                        raise RateLimitError(describe_rate_limit(
                            url, response, rate_limit_attempt,
                            f"exhausted all {RATE_LIMIT_MAX_RETRIES} rate-limit retries",
                        ))
                    if wait > budget_left:
                        # Sleeping a partial wait would just burn an attempt on a
                        # request that is certain to be refused, so stop here and
                        # let the next scheduled run try with a fresh budget.
                        # Deferring is only safe for a PRIMARY limit (zeroed
                        # budget header, same test describe_rate_limit uses):
                        # its reset is documented and at most an hour out, so a
                        # successor run is guaranteed fresh quota. A secondary
                        # limit that outlasted 600s of backoff is abuse
                        # detection with no promised end — that stays a failure.
                        raise RateLimitError(describe_rate_limit(
                            url, response, rate_limit_attempt,
                            f"the next wait of {wait:.0f}s exceeds the {budget_left:.0f}s left in the budget",
                        ), deferred_to_next_run=response.headers.get("X-RateLimit-Remaining") == "0")
                    rate_limit_attempt += 1
                    spend_rate_limit_budget(wait)
                    # Flushed because stdout is block-buffered under Actions: an
                    # unflushed print during a multi-minute sleep makes the job
                    # look hung with no explanation until the process exits.
                    print(
                        f"Rate limited (HTTP {response.status_code}) on {url} — retry "
                        f"{rate_limit_attempt}/{RATE_LIMIT_MAX_RETRIES} in {wait:.0f}s per {reason} "
                        f"({_rate_limit_slept:.0f}/{RATE_LIMIT_TOTAL_BUDGET}s of the budget used)",
                        flush=True,
                    )
                    time.sleep(wait)
                    continue

                if response.status_code in (401, 403):
                    try:
                        detail = response.json().get("message", response.reason)
                    except (ValueError, AttributeError):
                        detail = response.reason
                    raise AuthError(f"{response.status_code} for {url}: {detail}")

                # Transient gateway errors are raised into the handler below,
                # which owns the attempt counting and the short backoff.
                response.raise_for_status()
                note_request_budget(response)
                data = response.json()
                if not isinstance(data, list):
                    return data
                results.extend(data)
                url = response.links.get("next", {}).get("url")
                break  # Success; continue with the next page, if any.
            except requests.exceptions.RequestException as e:
                # Client errors are the server's final answer, so retrying only burns time
                status = e.response.status_code if e.response is not None else None
                if status is not None and 400 <= status < 500:
                    raise
                transient_attempt += 1
                if transient_attempt >= max_retries:
                    raise
                wait_time = 2 ** (transient_attempt - 1)
                if e.response is not None:
                    wait_time = parse_retry_after(e.response, default=wait_time)
                print(f"Retry {transient_attempt}/{max_retries}: {e}, waiting {wait_time:.0f}s", flush=True)
                time.sleep(wait_time)
    return results


def get_user_details(login: str) -> dict | None:
    """Get detailed user info (name, company, followers) with caching.

    Returns:
        dict with keys: login, name, company, followers, html_url
        None if fetch failed
    """
    if login in _user_cache:
        return _user_cache[login]

    try:
        user = github_request(f"{GITHUB_API}/users/{login}")
        details = {
            "login": login,
            "name": user.get("name"),
            "company": user.get("company"),
            "followers": user.get("followers", 0),
            "html_url": user.get("html_url", f"https://github.com/{login}"),
        }
        _user_cache[login] = details
        return details
    except (requests.exceptions.RequestException, AuthError) as e:
        # A missing user detail must never abort the run — the caller falls
        # back to a bare profile link.
        print(f"Failed to get user details for {login}: {e}")
        return None


def format_user_info(login: str, html_url: str) -> str:
    """Format user info string: 'login (Name, @Company, N 👥)' with link."""
    details = get_user_details(login)
    if not details:
        return f"[{login}]({html_url})"

    parts = []
    # Add real name if different from login
    if details["name"] and details["name"].lower() != login.lower():
        parts.append(details["name"])
    # Add company if present
    if details["company"]:
        company = details["company"].strip()
        if not company.startswith("@"):
            company = f"@{company}"
        parts.append(company)
    # Always add followers
    parts.append(f"{details['followers']} 👥")

    info = ", ".join(parts)
    return f"[{login}]({details['html_url']}) ({info})"


def get_org_repos() -> list[dict]:
    """Get all public repos in the organization (including forks)."""
    repos = github_request(f"{GITHUB_API}/orgs/{ORG_NAME}/repos?type=all&per_page=100")
    return [
        {
            "name": r["name"],
            "full_name": r["full_name"],
            "url": r["html_url"],
            "stargazers_count": r["stargazers_count"],
            "forks_count": r["forks_count"],
            # Empty repos (no commits) have no dependency graph page. A missing
            # size is treated as non-empty so we still scrape rather than skip.
            "is_empty": r.get("size") == 0,
            # The run does not look for new stars and forks on archived repos.
            "archived": r.get("archived", False),
            "created_at": r.get("created_at") or "",
        }
        for r in repos
        if not r.get("private", False)
    ]


def get_forks(repo_full_name: str) -> list[dict] | None:
    """Get forks for a repo.

    Returns:
        list[dict]: List of forks if successful
        None: If fetch failed
    """
    try:
        return github_request(f"{GITHUB_API}/repos/{repo_full_name}/forks?per_page=100")
    except AuthError as e:
        note_unread_forks(repo_full_name, str(e))
        return None
    except requests.exceptions.RequestException as e:
        note_unread_forks(repo_full_name, str(e))
        return None


def _parse_dependents(soup: BeautifulSoup) -> list[dict]:
    """Extract dependent repos from a parsed #dependents page.

    Read identities first. Metadata is only needed when main() prepares an
    actual new-dependent notification, after comparing with the saved state.
    """
    dependents = []
    for item in soup.select('.Box-row'):
        repo_link = item.select_one('a[data-hovercard-type="repository"]')
        if not repo_link:
            continue
        dep_full_name = repo_link.get('href', '').lstrip('/')
        if not dep_full_name or '/' not in dep_full_name:
            continue
        entry = {
            "full_name": dep_full_name,
            "url": f"https://github.com/{dep_full_name}",
            "stars": 0,
            "forks": 0,
        }
        dependents.append(entry)
    return dependents


def enrich_dependent(dependent: dict) -> dict:
    """Add the counts used in a new-dependent notification, retaining fallback."""
    entry = dict(dependent)
    full_name = entry["full_name"]
    try:
        repo_info = github_request(f"{GITHUB_API}/repos/{full_name}")
        entry["stars"] = repo_info.get("stargazers_count", 0)
        entry["forks"] = repo_info.get("forks_count", 0)
    except (requests.exceptions.RequestException, KeyError, ValueError) as e:
        print(f"Warning: Could not get info for dependent {full_name}: {e}")
    return entry


# GitHub serves 30 dependents per page. A repo past this many pages is not
# read at all rather than read in part: a partial list would drop the unread
# dependents from the state and announce them as new once they reappear.
MAX_DEPENDENTS_PAGES = 100

# Version of the forks lists in the state. A repo whose list has another version
# or none gets a silent baseline: such a list is outdated or was never read, so
# the difference to it is not news.
FORKS_SCOPE = 2

# Version of what get_dependents() reads. Bumped when it starts to see
# dependents it missed before, so the first run with the wider scrape records
# them silently instead of announcing long-standing dependents as new.
# 2: every package of the repo, every page (1 read the first page of the
# package GitHub happens to open the page on).
DEPENDENTS_SCOPE = 2

# github.com answered a 1-second request pace with 429 (Retry-After: 120)
# after 40 pages in 59 seconds (measured 2026-10-31). Reading every package
# and page means ~340 pages per run, so keep under that: one page per 2 s.
# That pace still drew two 429s over 137 pages; the retry in
# _fetch_dependents_page waits them out.
DEPENDENTS_PAGE_INTERVAL = 2.0
_last_dependents_request = float("-inf")


def _fetch_dependents_page(url: str, repo_full_name: str, max_retries: int) -> BeautifulSoup | None:
    """Fetch one /network/dependents page; None if it failed or is unrecognised."""
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; NetresearchBot/1.0)",
    }

    global _last_dependents_request
    for attempt in range(max_retries):
        try:
            wait = _last_dependents_request + DEPENDENTS_PAGE_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _last_dependents_request = time.monotonic()
            response = _html_session.get(url, headers=headers, timeout=30)
            if response.status_code in (429, 502, 503, 504):
                # Same defensive parse as the API path: an HTTP-date here used to
                # crash the scrape with a ValueError instead of retrying. This is
                # github.com HTML, not the API, so it keeps the short ladder — it
                # is a separate budget from the token's.
                retry_after = parse_retry_after(response, default=2 ** attempt)
                print(f"Retry {attempt + 1}/{max_retries}: {response.status_code} for {url}, waiting {retry_after:.0f}s", flush=True)
                time.sleep(retry_after)
                continue
            response.raise_for_status()

            soup = BeautifulSoup(response.text, 'html.parser')

            # Verify we got a valid dependents page by checking for expected elements
            # The page should have either dependents or a "No dependents" message
            if not soup.select_one('#dependents'):
                print(f"Warning: Could not find #dependents container for {repo_full_name} - page structure may have changed")
                return None  # Page structure changed, don't wipe state
            return soup
        except requests.exceptions.RequestException as e:
            if attempt < max_retries - 1:
                wait_time = 2 ** attempt
                print(f"Retry {attempt + 1}/{max_retries}: {e}, waiting {wait_time}s")
                time.sleep(wait_time)
            else:
                print(f"Failed to get dependents for {repo_full_name}: {e}")
                return None  # Fetch failed, don't wipe state

    return None  # All retries exhausted


def get_dependents(repo_full_name: str, repo_is_empty: bool = False, max_retries: int = 3) -> list[dict] | None:
    """Get dependents (repositories that depend on this repo) by scraping the network/dependents page.

    Reads every package GitHub lists for the repo and every page of each.
    GitHub opens the page on one package only, and not necessarily the one in
    use: netresearch/go-cron opens on its former module path
    github.com/netresearch/cron with 0 dependents, while
    github.com/netresearch/go-cron has the actual ones.

    Returns:
        list[dict]: List of dependent repos if successful
        None: If any page failed (to distinguish from "no dependents exist")
    """
    # An empty repo has no dependency graph, so /network/dependents renders the
    # "This repository is empty" page with no #dependents container. Treat it as
    # zero dependents rather than a scrape failure (avoids a false "page structure
    # may have changed" warning on every run).
    if repo_is_empty:
        return []

    url = f"https://github.com/{repo_full_name}/network/dependents"
    soup = _fetch_dependents_page(url, repo_full_name, max_retries)
    if soup is None:
        return None

    other_packages = [
        urljoin(url, item["href"])
        for item in soup.select(".select-menu-list a.select-menu-item[href*='package_id=']")
        if item.get("aria-checked") != "true"
    ]
    found: dict[str, dict] = {}
    for package_url in [None, *other_packages]:
        package = _read_package(soup, package_url, repo_full_name, max_retries)
        if package is None:
            return None  # an incomplete list would wipe the unread part
        for dependent in package:
            found.setdefault(dependent["full_name"], dependent)
    return list(found.values())


def _read_package(default_page: BeautifulSoup, package_url: str | None,
                  repo_full_name: str, max_retries: int) -> list[dict] | None:
    """Every dependent of one package, following "Next"; None if any page failed.

    package_url None is the package default_page was opened on.
    """
    page = default_page if package_url is None else None
    next_url = package_url
    dependents: list[dict] = []
    for _ in range(MAX_DEPENDENTS_PAGES):
        if page is None:
            page = _fetch_dependents_page(next_url, repo_full_name, max_retries)
            if page is None:
                return None
        dependents.extend(_parse_dependents(page))
        next_link = next((a for a in page.select(".paginate-container a[href]")
                          if a.get_text(strip=True) == "Next"), None)
        if next_link is None:
            return dependents
        next_url = urljoin("https://github.com/", next_link["href"])
        page = None
    print(f"Warning: {repo_full_name} has more than {MAX_DEPENDENTS_PAGES} pages of dependents in one package - not read")
    return None


def is_suspicious_empty(current: set, known: set, entity_type: str, repo_name: str) -> bool:
    """Check if getting 0 results when we had data before is suspicious.

    Returns True if we should preserve old state instead of using new empty data.
    """
    if len(current) == 0 and len(known) > 0:
        print(f"Warning: {entity_type} for {repo_name} went from {len(known)} to 0 - preserving old state")
        return True
    return False


OLD_ORG_NAME = "netresearch"


def migrate_renamed_org(state: dict) -> dict:
    """Carry state kept under the old organisation name over to the new one.

    The organisation was renamed from netresearch to lufox-digital on 2026-12-04.
    Without this, the first run after the rename finds no stored state for the
    renamed repositories and reports their existing stars and forks as new.
    """
    if ORG_NAME == OLD_ORG_NAME:
        return state  # old and new key are the same; moving would delete the entry
    repos = state.get("repos") or {}
    prefix = f"{OLD_ORG_NAME}/"
    for key in [k for k in repos if k.startswith(prefix)]:
        new_key = f"{ORG_NAME}/{key[len(prefix):]}"
        if new_key not in repos:
            repos[new_key] = repos[key]
        del repos[key]
    return state


def load_state() -> dict:
    """Load previous state from file."""
    if STATE_FILE.exists():
        return migrate_renamed_org(json.loads(STATE_FILE.read_text()))
    return {"repos": {}, "last_run": None}


def write_state(state: dict) -> None:
    """Write the state file verbatim, without interpreting what is in it."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


def save_state(state: dict) -> None:
    """Save the state of a COMPLETED run.

    Called from the tail of main() only, i.e. once every repo has been walked,
    which is also the definition of a run that did not give up — so this is
    where the deferral streak is cleared. Do not call it mid-loop: that would
    both stamp a last_run for a run that never finished and forgive a streak
    that is still going.
    """
    state["last_run"] = datetime.utcnow().isoformat()
    state[DEFERRED_GIVEUP_STREAK_KEY] = 0
    write_state(state)


def bump_deferred_giveup_streak() -> int:
    """Count this deferred give-up against the previous ones, and return the streak.

    Deliberately re-reads the file instead of taking main()'s in-memory state:
    by the time a give-up raises, that dict already holds fresh social data for
    the repos walked before the limit hit, and writing it would advance their
    seen-stars sets without the run having notified anything for the repos it
    never reached. Round-tripping the file touches the counter and nothing else,
    so the seen-stars data stays exactly as the previous run left it. For the
    same reason this must not go through save_state(), which stamps last_run —
    on a first-ever run that would suppress the first-run indexing and turn
    every existing stargazer into a "new" notification on the next run.
    """
    state = load_state()
    streak = state.get(DEFERRED_GIVEUP_STREAK_KEY, 0) + 1
    state[DEFERRED_GIVEUP_STREAK_KEY] = streak
    write_state(state)
    return streak


def clear_deferred_giveup_streak() -> None:
    """Clear the streak without saving the scan, for a run that walked every repo
    but could not deliver its digest. Re-reads the file for the reasons given in
    bump_deferred_giveup_streak()."""
    state = load_state()
    state[DEFERRED_GIVEUP_STREAK_KEY] = 0
    write_state(state)


def notify_matrix(text: str, html_body: str) -> None:
    """Send one message to Matrix via the Hookshot webhook.

    Hookshot's generic webhook posts `html` as the formatted body and `text` as
    the plain-text body that clients without HTML support show instead.
    """
    payload = {"text": text, "html": html_body}
    response = requests.post(MATRIX_WEBHOOK_URL, json=payload)
    response.raise_for_status()


_MARKDOWN_LINK = re.compile(r"\[([^\]\n]+)\]\((https://[^)\s]+)\)")


def markdown_links_to_html(line: str) -> str:
    """Render an event line, whose only markup is [text](url) links, as HTML."""
    return _MARKDOWN_LINK.sub(r'<a href="\2">\1</a>', html.escape(line, quote=True))


def plural(count: int, singular: str, plural_form: str | None = None) -> str:
    return f"{count} {singular if count == 1 else plural_form or singular + 's'}"


def run_log_url() -> str:
    """Link to this run's log, where the events beyond the digest cap are printed;
    the workflow's run list when not running in Actions."""
    server, repository, run_id = (os.environ.get(name) for name in
                                  ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    if server and repository and run_id:
        return f"{server}/{repository}/actions/runs/{run_id}"
    return FEED_URL


def digest_window(last_run: str | None) -> str:
    """Label the period a digest covers: everything since the previous completed
    run, which after a deferred or failed run is longer than a day."""
    if not last_run:
        return datetime.now(timezone.utc).date().isoformat()
    return f"since {datetime.fromisoformat(last_run):%Y-%m-%d %H:%M} UTC"


def build_digest(events: list[dict], window: str) -> tuple[str, str]:
    """Compose the daily digest as (plain text, HTML).

    The first line names the new stars, forks and dependents within `window`
    and stays visible; the event lines follow, collapsed in a <details> block.
    Each event is a dict with `kind` (star, fork, dependent), `count` and `line`.
    """
    totals = {kind: sum(e["count"] for e in events if e["kind"] == kind)
              for kind in ("star", "fork", "dependent")}
    summary = (
        f"📊 {ORG_NAME} {window}: ⭐ {plural(totals['star'], 'star')} · "
        f"🍴 {plural(totals['fork'], 'fork')} · "
        f"📦 {plural(totals['dependent'], 'dependent')}"
    )
    lines = [e["line"] for e in events[:MAX_DIGEST_LINES]]
    if len(events) > MAX_DIGEST_LINES:
        lines.append(f"+{len(events) - MAX_DIGEST_LINES} more, see the [run log]({run_log_url()})")
    text = "\n".join([f"{summary} ([?]({HELP_URL}))", *lines])
    body = "<br>".join(markdown_links_to_html(line) for line in lines)
    html_message = (
        f'<details><summary>{html.escape(summary)} (<a href="{HELP_URL}">?</a>)</summary>'
        f"{body}</details>"
    )
    return text, html_message


def is_created_after(created_at: str | None, moment: str) -> bool:
    """Whether GitHub's created_at ("…Z", whole seconds) is later than a stored UTC
    time (no offset, microseconds). False when created_at is missing or unreadable."""
    try:
        created = datetime.fromisoformat(created_at or "")
    except ValueError:
        return False
    return as_utc(created) > as_utc(datetime.fromisoformat(moment))


def as_utc(value: datetime) -> datetime:
    """Read a time without an offset as UTC."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def main():
    if not GITHUB_TOKEN:
        raise AuthError("no token in the environment")
    state = load_state()
    scan_start = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    repos = get_org_repos()
    previous_run = state.get("last_run")
    is_first_run = not previous_run
    saved_repos = len(state.get("repos", {}))
    if len(repos) < MIN_LISTED_SHARE * saved_repos:
        raise ListingTooSmallError(f"GitHub lists {len(repos)} public repositories of {ORG_NAME}, but the saved "
                                   f"state holds {saved_repos}.")
    # A scan takes about 20 minutes and lists the repositories first, so a repo
    # created during the previous scan is newer than its start, not its end.
    previous_scan_start = state.get("last_scan_start") or previous_run
    state["last_scan_start"] = scan_start

    total_new = {"stars": 0, "forks": 0, "dependents": 0}
    events = []
    repos_with_dependents = unread_dependents = 0

    for repo in repos:
        repo_name = repo["full_name"]
        archived = repo.get("archived", False)
        repo_state = state.get("repos", {}).get(repo_name, {})
        # Track if this repo had dependents tracking before any state migrations,
        # read with the current scope (see DEPENDENTS_SCOPE)
        had_dependents_tracking = (isinstance(repo_state, dict) and "dependents" in repo_state
                                   and repo_state.get("dependents_scope") == DEPENDENTS_SCOPE)
        # The oldest state format is a list of stargazers without a count
        if isinstance(repo_state, list):
            repo_state = {}
        # Without a stored value there is nothing to compare with: what the repo
        # already has is recorded silently. A repo created since the previous
        # scan began is the exception, because everything on it is new.
        is_new_repo = not is_first_run and is_created_after(repo.get("created_at"), previous_scan_start)

        # Stars: only the count is readable, see the README
        star_count = repo["stargazers_count"]
        known_star_count = repo_state.get("star_count", 0 if is_new_repo else None)
        if archived:
            star_count = known_star_count
        elif not is_first_run and known_star_count is not None and star_count > known_star_count:
            gained = star_count - known_star_count
            msg = f"⭐ [{repo['name']}]({repo['url']}) gained {plural(gained, 'new star')}"
            events.append({"kind": "star", "count": gained, "line": msg})
            print(f"Stars: +{gained} -> {repo_name}")
            total_new["stars"] += gained

        # Forks
        known_forks = set(repo_state.get("forks", []))
        forks_to_save = list(known_forks)
        forks_scope_to_save = FORKS_SCOPE if is_new_repo else repo_state.get("forks_scope")
        announce_forks = not is_first_run and forks_scope_to_save == FORKS_SCOPE
        forks = None if archived else get_forks(repo_name)
        if forks is not None:
            current_forks = {f["owner"]["login"] for f in forks}
            if not is_suspicious_empty(current_forks, known_forks, "forks", repo_name):
                for fork in forks:
                    owner = fork["owner"]
                    if announce_forks and owner["login"] not in known_forks:
                        user_info = format_user_info(owner["login"], owner["html_url"])
                        fork_url = fork.get("html_url", f"https://github.com/{fork['full_name']}")
                        msg = f"🍴 [{repo['name']}]({repo['url']}) forked by {user_info} → [{fork['full_name']}]({fork_url})"
                        events.append({"kind": "fork", "count": 1, "line": msg})
                        print(f"Fork: {owner['login']} -> {repo_name}")
                        total_new["forks"] += 1
                forks_to_save = list(current_forks)
                forks_scope_to_save = FORKS_SCOPE

        # Dependents (repositories using this repo)
        known_dependents = set(repo_state.get("dependents", []))
        dependents_scope_to_save = repo_state.get("dependents_scope")
        dependents = get_dependents(repo_name, repo_is_empty=repo.get("is_empty", False))
        if known_dependents:
            repos_with_dependents += 1
            unread_dependents += not dependents
        if dependents is not None:
            current_dependents = {d["full_name"] for d in dependents}
            if is_suspicious_empty(current_dependents, known_dependents, "dependents", repo_name):
                dependents_to_save = list(known_dependents)
            else:
                new_dependents = current_dependents - known_dependents
                for dependent in dependents:
                    if dependent["full_name"] in new_dependents:
                        # Only notify if not first run AND dependents were already being tracked for this repo
                        if not is_first_run and had_dependents_tracking:
                            dependent = enrich_dependent(dependent)
                            msg = f"📦 [{repo['name']}]({repo['url']}) is now used by [{dependent['full_name']}]({dependent['url']}) ({dependent['stars']} ⭐, {dependent['forks']} 🍴)"
                            events.append({"kind": "dependent", "count": 1, "line": msg})
                            print(f"Dependent: {dependent['full_name']} -> {repo_name}")
                        total_new["dependents"] += 1
                dependents_to_save = list(current_dependents)
                dependents_scope_to_save = DEPENDENTS_SCOPE
        else:
            dependents_to_save = list(known_dependents)

        # Update state
        if "repos" not in state:
            state["repos"] = {}
        state["repos"][repo_name] = {
            "star_count": star_count,
            "forks": forks_to_save,
            "forks_scope": forks_scope_to_save,
            "dependents": dependents_to_save,
            "dependents_scope": dependents_scope_to_save,
        }

    # One digest per run, and none on a day without events.
    digest_sent = False
    send_error = None
    if events:
        text, html_body = build_digest(events, digest_window(previous_run))
        try:
            notify_matrix(text, html_body)
            digest_sent = True
        except requests.exceptions.RequestException as e:
            send_error = type(e).__name__
            print(f"Failed to send the Matrix digest. Error: {send_error}")

    # The whole day is one message, so an undelivered digest must not advance
    # the seen-stars data: the next run detects the same events and sends them.
    if send_error:
        clear_deferred_giveup_streak()
    else:
        save_state(state)

    if is_first_run:
        totals = sum(
            (r.get("star_count") or 0) + len(r.get("forks", [])) + len(r.get("dependents", []))
            for r in state["repos"].values()
        )
        print(f"Initial run - indexed {totals} existing entries")
    else:
        print(f"Found: {total_new['stars']} star(s), {total_new['forks']} fork(s), {total_new['dependents']} dependent(s)")
        print(f"Digest: {'sent' if digest_sent else 'not sent'} ({len(events)} event line(s))")

    # Single repos whose forks could not be read are a ::warning::. Nearly all of
    # them are an error, because nobody reads the warning of a green run.
    active = sum(1 for repo in repos if not repo.get("archived", False))
    nearly_all_unread = bool(_unread_forks) and len(_unread_forks) >= UNREAD_FORKS_SHARE * active
    unread_summary = f"The forks of {len(_unread_forks)} of {active} active repositories could not be read"
    if _unread_forks:
        if send_error or not nearly_all_unread:
            print(f"::warning::{unread_summary}. The rest was processed normally.")
        for name, reason in sorted(_unread_forks.items()):
            print(f"  - {name}: {reason}")

    dependents_failure = None
    if unread_dependents and unread_dependents >= UNREAD_DEPENDENTS_SHARE * repos_with_dependents:
        dependents_failure = (f"The dependents of {unread_dependents} of {repos_with_dependents} repositories with "
                              f"known dependents could not be read")
        if send_error:
            print(f"::warning::{dependents_failure}.")

    if send_error:
        raise DigestNotSentError(f"The Matrix digest with {len(events)} event line(s) was not "
                                 f"delivered ({send_error}).")
    failures = []
    if nearly_all_unread:
        failures.append(f"{unread_summary}, for example {next(iter(_unread_forks.values()))}.")
    if dependents_failure:
        failures.append(f"{dependents_failure}, the reasons are in the log.")
    if failures:
        raise NearlyAllUnreadError(" ".join(failures))


def run() -> int:
    """Process exit code for main(), separating designed hand-overs from failures.

    The deferred give-up (primary budget spent, wait to reset exceeds the
    per-run sleep budget) is the script doing exactly what its comments
    promise, so it must not produce a red run — a red run for a non-actionable,
    self-healing condition trains people to ignore red runs. It exits 0 with a
    ::warning:: carrying the same diagnostic text. Safe because the give-up
    raises out of the repo loop BEFORE any notification is sent and before
    save_state(), so the state file on disk is still the downloaded previous
    state — bar the deferral counter below, which is written on its own — and
    re-uploading it advances no seen-stars data.

    Every other rate-limit give-up stays red: a secondary limit that outlasts
    the budget mid-processing is abuse detection with no documented reset, and
    exhausting all retries means waits that FIT the budget never cleared the
    limit. A run of red ones means the token's hourly budget is genuinely too
    small for ~280 repos at this cadence, and the cadence or the request count
    has to give.

    A green hand-over is only sound while there is a successor that can do the
    work, so deferrals are counted across runs and the MAX_CONSECUTIVE_DEFERRALS
    one turns red anyway: at that point the hand-over has been going on longer
    than a single hourly reset, and permanent quota starvation must not hide
    behind an endless row of green runs that process nothing.
    """
    try:
        main()
    except RateLimitError as e:
        if e.deferred_to_next_run:
            streak = bump_deferred_giveup_streak()
            if streak >= MAX_CONSECUTIVE_DEFERRALS:
                print(f"::error::{e} This is give-up {streak} in a row, with no completed run in "
                      f"between. The token's budget is not momentarily drained, it is too small for this "
                      f"cadence — reduce the schedule or the request count.")
                return 1
            print(f"::warning::{e} Working as designed: the next scheduled run retries with a fresh "
                  f"budget (consecutive deferral {streak} of {MAX_CONSECUTIVE_DEFERRALS} before this "
                  f"turns red).")
            return 0
        print(f"::error::{e} The next scheduled run retries with a fresh budget.")
        return 1
    except DigestNotSentError as e:
        print(f"::error::{e} The seen-stars data was not saved, so the next run sends these "
              f"events again.")
        return 1
    except NearlyAllUnreadError as e:
        print(f"::error::{e} What the run did read is saved.")
        return 1
    except ListingTooSmallError as e:
        print(f"::error::{e} Nothing was scanned or saved. Check the organisation name. If the organisation "
              f"really is that small now, delete all artifacts named stars-state: the next run then starts anew.")
        return 1
    except AuthError as e:
        print(f"::error::{e}. The run uses the workflow's own GITHUB_TOKEN; it needs a value and must be able "
              f"to list the public repositories of {ORG_NAME}.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
