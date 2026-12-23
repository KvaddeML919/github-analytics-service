"""GitHub API helpers, search functions, and per-user query functions."""

import atexit
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from config import (
    GITHUB_API,
    SEARCH_API_DELAY_SECONDS,
    MAX_RATE_LIMIT_WAIT,
    PR_BRANCH_WORKERS,
    config,
)
from logger import info, warning, error

# Type aliases for better type safety
Headers = Dict[str, str]
SearchResult = Tuple[int, List[Dict[str, Any]]]
GitHubItem = Dict[str, Any]
CommitItem = Dict[str, Any]
PullRequestItem = Dict[str, Any]

# Transient server-side statuses that are worth retrying.
_TRANSIENT_STATUS_CODES = {500, 502, 503, 504}

# Captured at import time so tests that monkeypatch ``requests.get`` keep
# working: when the attribute is replaced we bypass the pooled session.
_DEFAULT_REQUESTS_GET = requests.get
_DEFAULT_REQUESTS_POST = requests.post

# PR reference patterns. Search results link PRs through the REST API URL
# (``.../repos/{owner}/{repo}/pulls/{n}``) or, for issue-shaped payloads,
# the issue URL. HTML links are the fallback.
_PR_API_REF_RE = re.compile(r".*/repos/([^/]+)/([^/]+)/(?:pulls|issues)/(\d+)")
_PR_HTML_REF_RE = re.compile(r".*/([^/]+)/([^/]+)/pull/(\d+)")

# Per-thread keep-alive sessions (main thread + search call paths).
_MAIN_SESSION_LOCAL = threading.local()
_OPEN_SESSIONS: List[requests.Session] = []
_SESSIONS_LOCK = threading.Lock()


def _close_open_sessions() -> None:
    """Close every tracked session (registered with ``atexit``)."""
    with _SESSIONS_LOCK:
        sessions = list(_OPEN_SESSIONS)
        _OPEN_SESSIONS.clear()
    for session in sessions:
        try:
            session.close()
        except Exception:  # pragma: no cover - best-effort cleanup
            pass


atexit.register(_close_open_sessions)


def _get_session(
    local_storage: Optional[threading.local] = None,
    tracked_sessions: Optional[List[requests.Session]] = None,
    lock: Optional[threading.Lock] = None,
) -> requests.Session:
    """Return this thread's cached ``requests.Session``, creating it lazily."""
    if local_storage is None:
        local_storage = _MAIN_SESSION_LOCAL
    if tracked_sessions is None:
        tracked_sessions = _OPEN_SESSIONS
    if lock is None:
        lock = _SESSIONS_LOCK

    session = getattr(local_storage, "session", None)
    if session is None:
        session = requests.Session()
        local_storage.session = session
        with lock:
            tracked_sessions.append(session)
    return session


def _reset_session(local_storage: Optional[threading.local] = None) -> None:
    """Drop this thread's cached session so a dead socket is never reused."""
    if local_storage is None:
        local_storage = _MAIN_SESSION_LOCAL

    session = getattr(local_storage, "session", None)
    if session is None:
        return
    local_storage.session = None
    with _SESSIONS_LOCK:
        if session in _OPEN_SESSIONS:
            _OPEN_SESSIONS.remove(session)
    try:
        session.close()
    except Exception:  # pragma: no cover - best-effort cleanup
        pass


def _http_get(
    url: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Headers] = None,
    timeout: Optional[int] = None,
    local_storage: Optional[threading.local] = None,
    tracked_sessions: Optional[List[requests.Session]] = None,
    lock: Optional[threading.Lock] = None,
) -> requests.Response:
    """GET ``url`` reusing a keep-alive session.

    If ``requests.get`` has been monkeypatched (tests), delegate to it directly
    so existing mocks keep behaving exactly as before.
    """
    if requests.get is not _DEFAULT_REQUESTS_GET:
        return requests.get(url, params=params, headers=headers, timeout=timeout)

    session = _get_session(local_storage, tracked_sessions, lock)
    return session.get(url, params=params, headers=headers, timeout=timeout)


def _http_post(
    url: str,
    *,
    json: Optional[Dict[str, Any]] = None,
    headers: Optional[Headers] = None,
    timeout: Optional[int] = None,
) -> requests.Response:
    """POST ``url`` reusing a keep-alive session.

    Mirrors ``_http_get``: when ``requests.post`` has been monkeypatched
    (tests), delegate to it directly so those mocks keep working.
    """
    if requests.post is not _DEFAULT_REQUESTS_POST:
        return requests.post(url, json=json, headers=headers, timeout=timeout)

    session = _get_session()
    return session.post(url, json=json, headers=headers, timeout=timeout)


def _graphql_url() -> str:
    """Derive the GraphQL endpoint from the configured REST API base."""
    base = GITHUB_API.rstrip("/")
    if base.endswith("/api/v3"):
        # GitHub Enterprise Server: https://host/api/v3 -> https://host/api/graphql
        return base[:-3] + "/graphql"
    return f"{base}/graphql"


def _get_header(resp: requests.Response, name: str, default: Any = None) -> Any:
    """Read a response header case-insensitively, tolerating headerless fakes."""
    headers = getattr(resp, "headers", None) or {}
    target = name.lower()
    try:
        for key, value in headers.items():
            if str(key).lower() == target:
                return value
    except AttributeError:  # pragma: no cover - defensive
        return default
    try:
        return headers.get(name, default)
    except AttributeError:  # pragma: no cover - defensive
        return default


def _parse_retry_after(value: Optional[str]) -> Optional[int]:
    """Parse a ``Retry-After`` header into whole seconds, or ``None``."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            seconds = float(text)
        except ValueError:
            try:
                parsed = parsedate_to_datetime(text)
            except (TypeError, ValueError, OverflowError):
                return None
            if parsed is None:  # pragma: no cover - defensive
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            seconds = (parsed - datetime.now(timezone.utc)).total_seconds()
    if seconds <= 0:
        return None
    return math.ceil(seconds)


def _is_rate_limit_response(resp: requests.Response) -> bool:
    """Return True only when the response really signals a rate limit."""
    status = getattr(resp, "status_code", None)
    if status == 429:
        return True
    if status != 403:
        return False

    if _get_header(resp, "Retry-After") is not None:
        return True
    if str(_get_header(resp, "X-RateLimit-Remaining")) == "0":
        return True

    headers = getattr(resp, "headers", None) or {}
    text = getattr(resp, "text", "") or ""
    message = ""
    if not text:
        try:
            payload = resp.json()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            message = payload.get("message") or ""
    body = f"{text} {message}".lower()
    if "rate limit" in body or "abuse" in body:
        return True
    # Headerless/bodyless 403s (e.g. simple test doubles) keep legacy behaviour.
    if not headers and not body.strip():
        return True
    return False


def set_api_base(api_base: str) -> None:
    """Set the API base used by subsequent requests for the active profile."""
    global GITHUB_API
    GITHUB_API = api_base.rstrip("/")


def _handle_rate_limit(resp: requests.Response, attempt: int, max_attempts: int) -> int:
    """Handle rate-limit responses (403/429). Sleeps and returns seconds waited."""
    remaining_raw = _get_header(resp, "X-RateLimit-Remaining")
    limit = _get_header(resp, "X-RateLimit-Limit", "unknown")

    retry_after = _parse_retry_after(_get_header(resp, "Retry-After"))
    if retry_after is not None:
        # Explicit server instruction wins over reset/backoff heuristics.
        wait = max(retry_after, 1)
    elif remaining_raw is not None and str(remaining_raw) == "0":
        # Primary rate limit: wait for the quota window to reset.
        reset_raw = _get_header(resp, "X-RateLimit-Reset")
        try:
            reset_ts = int(reset_raw)
        except (TypeError, ValueError):
            reset_ts = int(time.time()) + 60
        wait = max(reset_ts - int(time.time()) + 1, 5)
    else:
        # Secondary rate limit (or a bare 429): exponential backoff.
        wait = 15 * (2 ** max(attempt - 1, 0))

    wait = min(wait, MAX_RATE_LIMIT_WAIT)

    remaining = remaining_raw if remaining_raw is not None else "0"

    info(f"    Rate limited (attempt {attempt}/{max_attempts}). "
         f"Remaining: {remaining}/{limit}. Waiting {wait}s ...")

    time.sleep(wait)
    return wait


def _search_request(
    url: str,
    params: Dict[str, Any],
    headers: Headers,
    accept: Optional[str] = None,
    per_page: int = 1,
) -> SearchResult:
    """Execute a GitHub search and return (total_count, items)."""
    req_headers = {**headers}
    if accept:
        req_headers["Accept"] = accept
    params = {**params, "per_page": per_page, "page": 1}

    last_response: Optional[requests.Response] = None
    for attempt in range(1, config.max_retries + 1):
        last_response = None
        try:
            resp = _http_get(url, params=params, headers=req_headers, timeout=config.request_timeout_seconds)
        except requests.exceptions.Timeout:
            error(f"    Request timeout (attempt {attempt}/{config.max_retries}): {config.request_timeout_seconds}s timeout exceeded")
            time.sleep(5 * attempt)
            continue
        except requests.exceptions.ConnectionError as exc:
            _reset_session()
            error(f"    Connection error (attempt {attempt}/{config.max_retries}): {exc}")
            time.sleep(5 * attempt)
            continue
        except requests.exceptions.RequestException as exc:
            error(f"    Request error (attempt {attempt}/{config.max_retries}): {exc}")
            time.sleep(5 * attempt)
            continue
        last_response = resp

        if _is_rate_limit_response(resp):
            _handle_rate_limit(resp, attempt, config.max_retries)
            continue

        if resp.status_code in _TRANSIENT_STATUS_CODES:
            error(f"    Server error (attempt {attempt}/{config.max_retries}): HTTP {resp.status_code}")
            if attempt < config.max_retries:
                time.sleep(5 * attempt)
                continue

        resp.raise_for_status()
        data = resp.json()
        return data.get("total_count", 0), data.get("items", [])

    error("    Max retries exceeded")
    if last_response is not None:
        last_response.raise_for_status()
    raise requests.exceptions.RetryError("Max retries exceeded for GitHub Search API request")


def _search_count(
    endpoint: str, query: str, headers: Headers, accept: Optional[str] = None,
) -> int:
    """Run a search and return only the total_count."""
    count, _ = _search_request(
        f"{GITHUB_API}{endpoint}", {"q": query}, headers, accept,
    )
    return count


def _fetch_search_page(
    url: str, query: str, page: int, per_page: int, headers: Headers,
    accept: Optional[str] = None,
) -> SearchResult:
    """Fetch a single page of a GitHub search, with the retry policy applied.

    Returns ``(total_count, items)``. Rate limits, transient server errors,
    timeouts, and connection errors are retried; exhausted retries raise.
    """
    req_headers = {**headers}
    if accept:
        req_headers["Accept"] = accept
    params = {"q": query, "per_page": per_page, "page": page}

    last_response: Optional[requests.Response] = None
    for attempt in range(1, config.max_retries + 1):
        last_response = None
        try:
            resp = _http_get(url, params=params, headers=req_headers, timeout=config.request_timeout_seconds)
        except requests.exceptions.Timeout:
            error(f"    Request timeout (attempt {attempt}/{config.max_retries}): {config.request_timeout_seconds}s timeout exceeded")
            time.sleep(5 * attempt)
            continue
        except requests.exceptions.ConnectionError as exc:
            _reset_session()
            error(f"    Connection error (attempt {attempt}/{config.max_retries}): {exc}")
            time.sleep(5 * attempt)
            continue
        except requests.exceptions.RequestException as exc:
            error(f"    Request error (attempt {attempt}/{config.max_retries}): {exc}")
            time.sleep(5 * attempt)
            continue
        last_response = resp

        if _is_rate_limit_response(resp):
            _handle_rate_limit(resp, attempt, config.max_retries)
            continue

        if resp.status_code in _TRANSIENT_STATUS_CODES:
            error(f"    Server error (attempt {attempt}/{config.max_retries}): HTTP {resp.status_code}")
            if attempt < config.max_retries:
                time.sleep(5 * attempt)
                continue

        resp.raise_for_status()
        data = resp.json()
        return data.get("total_count", 0), data.get("items", [])

    error("    Max retries exceeded")
    if last_response is not None:
        last_response.raise_for_status()
    raise requests.exceptions.RetryError("Max retries exceeded for GitHub Search API request")


def _paginate_search(
    url: str,
    query: str,
    total_count: int,
    first_page_items: List[GitHubItem],
    headers: Headers,
    accept: Optional[str] = None,
) -> SearchResult:
    """Keep fetching pages until the result cap or the last page is reached.

    ``first_page_items`` are the already-fetched items for page 1, so no
    duplicate request is made. Emits the standard truncation warning when the
    query exceeds GitHub's search pagination limit.
    """
    per_page = config.search_results_per_page
    all_items: List[GitHubItem] = list(first_page_items)
    items = first_page_items
    page = 1

    while True:
        result_limit = min(total_count, config.github_search_results_limit)
        if len(all_items) >= result_limit or len(items) < per_page:
            break

        page += 1
        delay()
        total_count, items = _fetch_search_page(url, query, page, per_page, headers, accept)
        all_items.extend(items)

    if total_count > config.github_search_results_limit:
        warning(
            f"    Search returned {total_count} results; GitHub limits search pagination "
            f"to {config.github_search_results_limit}. Fetched {len(all_items)} items; "
            "item-based metrics may be incomplete."
        )

    return total_count, all_items


def _search_all_items(
    endpoint: str, query: str, headers: Headers, accept: Optional[str] = None,
) -> SearchResult:
    """Paginate through all search results (GitHub caps at 1000)."""
    url = f"{GITHUB_API}{endpoint}"
    per_page = config.search_results_per_page
    total_count, items = _fetch_search_page(url, query, 1, per_page, headers, accept)
    return _paginate_search(url, query, total_count, items, headers, accept)


def _dedupe_search_items(items: List[GitHubItem]) -> List[GitHubItem]:
    """Remove duplicate search items by stable key, preserving order.

    Records with no usable key are kept as-is because they cannot be compared
    safely.
    """
    deduped: List[GitHubItem] = []
    seen: set = set()
    for item in items:
        key = (
            item.get("sha")
            or item.get("html_url")
            or item.get("url")
            or item.get("id")
        )
        if not key:
            deduped.append(item)
            continue
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def _search_all_items_sliced(
    endpoint: str,
    query_builder: Callable[[str, str], str],
    since: str,
    until: str,
    headers: Headers,
    accept: Optional[str] = None,
) -> SearchResult:
    """Search a date range, bisecting it when GitHub's 1,000-result cap is hit.

    ``query_builder`` receives ``(slice_since, slice_until)`` ISO date strings
    and returns the query for that slice. Queries that fit inside the cap cost
    exactly the same number of API calls as ``_search_all_items``.
    """
    try:
        start_d = date.fromisoformat(since)
        end_d = date.fromisoformat(until)
    except (TypeError, ValueError):
        return _search_all_items(endpoint, query_builder(since, until), headers, accept=accept)

    if start_d > end_d:
        return _search_all_items(endpoint, query_builder(since, until), headers, accept=accept)

    url = f"{GITHUB_API}{endpoint}"
    query = query_builder(since, until)
    per_page = config.search_results_per_page

    total_count, first_page_items = _fetch_search_page(url, query, 1, per_page, headers, accept)

    if total_count <= config.github_search_results_limit or start_d >= end_d:
        # Fits inside the cap (or cannot be split any further): behave exactly
        # like _search_all_items, including its truncation warning.
        return _paginate_search(url, query, total_count, first_page_items, headers, accept)

    info(
        f"    Search returned {total_count} results for {since}..{until}; "
        f"splitting date range to avoid GitHub's {config.github_search_results_limit}-result cap ..."
    )

    mid_d = start_d + timedelta(days=(end_d - start_d).days // 2)
    mid = mid_d.isoformat()
    next_day = (mid_d + timedelta(days=1)).isoformat()

    delay()
    _, left_items = _search_all_items_sliced(
        endpoint, query_builder, since, mid, headers, accept=accept,
    )
    delay()
    _, right_items = _search_all_items_sliced(
        endpoint, query_builder, next_day, until, headers, accept=accept,
    )

    return total_count, _dedupe_search_items(left_items + right_items)


def delay() -> None:
    """Sleep between search API calls to respect rate limits."""
    time.sleep(SEARCH_API_DELAY_SECONDS)


# ---------------------------------------------------------------------------
# Per-user query functions
# ---------------------------------------------------------------------------

def get_pr_count(username: str, since: str, until: str, headers: Headers, org: str) -> int:
    """Count PRs opened by the user in the lookback window."""
    return _search_count(
        "/search/issues",
        f"type:pr author:{username} org:{org} created:{since}..{until}",
        headers,
    )


def get_merged_prs(username: str, since: str, until: str, headers: Headers, org: str) -> SearchResult:
    """Return (merged_count, all merged PR items) with pagination."""
    return _search_all_items_sliced(
        "/search/issues",
        lambda s, u: f"type:pr author:{username} org:{org} is:merged created:{s}..{u}",
        since,
        until,
        headers,
    )


def get_unmerged_prs(username: str, since: str, until: str, headers: Headers, org: str) -> SearchResult:
    """Return (count, items) for all unmerged PRs (open, draft, and closed-without-merging)."""
    return _search_all_items_sliced(
        "/search/issues",
        lambda s, u: f"type:pr author:{username} org:{org} is:unmerged created:{s}..{u}",
        since,
        until,
        headers,
    )


def get_old_merged_prs(username: str, since: str, headers: Headers, org: str) -> SearchResult:
    """PRs created before the window but merged during it."""
    return _search_all_items(
        "/search/issues",
        f"type:pr author:{username} org:{org} is:merged created:<{since} merged:>={since}",
        headers,
    )


def get_old_open_prs(username: str, since: str, headers: Headers, org: str) -> SearchResult:
    """PRs created before the window that are still open (may have recent commits)."""
    return _search_all_items(
        "/search/issues",
        f"type:pr author:{username} org:{org} is:open created:<{since}",
        headers,
    )


def get_commits_with_items(
    username: str, since: str, headers: Headers, org: str, until: Optional[str] = None,
) -> SearchResult:
    """Return (commit_count, all commit items) with pagination.

    When ``until`` is given the search is date-bounded and bisected if needed;
    otherwise the original open-ended ``author-date:>=since`` query is used.
    """
    accept = "application/vnd.github.cloak-preview+json"
    if until is None:
        return _search_all_items(
            "/search/commits",
            f"author:{username} org:{org} author-date:>={since}",
            headers,
            accept=accept,
        )
    return _search_all_items_sliced(
        "/search/commits",
        lambda s, u: f"author:{username} org:{org} author-date:{s}..{u}",
        since,
        until,
        headers,
        accept=accept,
    )


def get_reviews_given(username: str, since: str, until: str, headers: Headers, org: str) -> int:
    """Count PRs where the user submitted a review in the lookback window."""
    return _search_count(
        "/search/issues",
        f"type:pr reviewed-by:{username} org:{org} created:{since}..{until}",
        headers,
    )


def get_prs_commented_on(username: str, since: str, until: str, headers: Headers, org: str) -> int:
    """Count other authors' PRs where this user left comments."""
    return _search_count(
        "/search/issues",
        f"type:pr commenter:{username} -author:{username} org:{org} created:{since}..{until}",
        headers,
    )


# ---------------------------------------------------------------------------
# PR-level fetchers (use thread pools)
# ---------------------------------------------------------------------------

def fetch_pr_branch_commits(
    pr_items: List[PullRequestItem], headers: Headers, username: str,
) -> List[CommitItem]:
    """Fetch commit objects from PR branches authored by ``username``.

    GitHub's commit search only indexes default-branch commits. For
    squash-merged PRs the individual branch commits are lost, and
    open/draft PR branches are never on the default branch. This
    retrieves them via the PR commits endpoint.

    Returns a list of commit dicts (deduplicated by SHA).
    """
    total = len(pr_items)
    if not total:
        return []
    info(f"  Fetching PR branch commits ({total} PRs) ...")

    uname = username.lower()

    pool_local = threading.local()
    pool_sessions: List[requests.Session] = []
    pool_sessions_lock = threading.Lock()

    def _fetch_commits_for_pr(item: PullRequestItem) -> List[CommitItem]:
        pr_url = (item.get("pull_request") or {}).get("url")
        if not pr_url:
            return []
        pr_match = re.match(r".*/repos/([^/]+/[^/]+)/pulls/(\d+)", pr_url)
        repo_name = pr_match.group(1) if pr_match else None
        pr_number = pr_match.group(2) if pr_match else None
        pr_label = (
            f"{repo_name}#{pr_number}" if (repo_name and pr_number)
            else (repo_name or pr_url)
        )
        try:
            result = []
            raw_total = 0
            page = 1
            while True:
                page_commits: Optional[List[CommitItem]] = None
                for attempt in range(1, config.max_retries + 1):
                    try:
                        resp = _http_get(
                            f"{pr_url}/commits",
                            headers=headers,
                            params={"per_page": config.commits_per_page, "page": page},
                            timeout=config.request_timeout_seconds,
                            local_storage=pool_local,
                            tracked_sessions=pool_sessions,
                            lock=pool_sessions_lock,
                        )
                    except requests.exceptions.ConnectionError as exc:
                        _reset_session(pool_local)
                        if attempt < config.max_retries:
                            time.sleep(min(2 ** (attempt - 1), 10))
                            continue
                        warning(
                            f"    Warning: failed to fetch commits for PR {pr_label} "
                            f"(page {page}): {exc}"
                        )
                        break
                    except requests.exceptions.RequestException as exc:
                        if attempt < config.max_retries:
                            time.sleep(min(2 ** (attempt - 1), 10))
                            continue
                        warning(
                            f"    Warning: failed to fetch commits for PR {pr_label} "
                            f"(page {page}): {exc}"
                        )
                        break

                    if _is_rate_limit_response(resp):
                        if attempt < config.max_retries:
                            _handle_rate_limit(resp, attempt, config.max_retries)
                            continue
                        warning(
                            f"    Warning: failed to fetch commits for PR {pr_label} "
                            f"(HTTP {resp.status_code})."
                        )
                        break

                    if resp.status_code in _TRANSIENT_STATUS_CODES:
                        if attempt < config.max_retries:
                            time.sleep(min(2 ** (attempt - 1), 10))
                            continue
                        warning(
                            f"    Warning: failed to fetch commits for PR {pr_label} "
                            f"(HTTP {resp.status_code})."
                        )
                        break

                    if resp.status_code != 200:
                        warning(
                            f"    Warning: failed to fetch commits for PR {pr_label} "
                            f"(HTTP {resp.status_code})."
                        )
                        break

                    page_commits = resp.json()
                    break

                if page_commits is None:
                    # Give up on this PR but keep commits from earlier pages.
                    break

                raw_total += len(page_commits)
                for commit in page_commits:
                    author = commit.get("author")
                    if author is None or author.get("login", "").lower() != uname:
                        continue
                    if repo_name:
                        commit.setdefault("repository", {})["full_name"] = repo_name
                    result.append(commit)

                if len(page_commits) < config.commits_per_page:
                    break
                page += 1

            if raw_total >= config.pr_commits_hard_cap:
                warning(
                    f"    Warning: PR {pr_label} hit GitHub's "
                    f"{config.pr_commits_hard_cap}-commit limit on the PR commits "
                    "endpoint; its commit data may be incomplete."
                )

            return result
        except requests.exceptions.RequestException as exc:
            warning(f"    Warning: failed to fetch commits for PR: {exc}")
        return []

    # Use dict for O(1) lookups and to maintain order
    commits_by_sha: Dict[str, CommitItem] = {}

    try:
        with ThreadPoolExecutor(max_workers=config.pr_branch_workers) as pool:
            for batch in pool.map(_fetch_commits_for_pr, pr_items):
                for commit in batch:
                    sha = commit.get("sha")
                    if sha and sha not in commits_by_sha:
                        commits_by_sha[sha] = commit
    finally:
        with pool_sessions_lock:
            sessions = list(pool_sessions)
            pool_sessions.clear()
        for session in sessions:
            try:
                session.close()
            except Exception:  # pragma: no cover - best-effort cleanup
                pass

    return list(commits_by_sha.values())


# ---------------------------------------------------------------------------
# PR size & first-review details (batched GraphQL)
# ---------------------------------------------------------------------------

def _parse_pr_ref(item: PullRequestItem) -> Optional[Tuple[str, str, int]]:
    """Extract ``(owner, repo, number)`` from a search result PR item."""
    pull_request = item.get("pull_request")
    api_url = (pull_request.get("url") if isinstance(pull_request, dict) else None) or item.get("url")
    if api_url:
        match = _PR_API_REF_RE.match(str(api_url))
        if match:
            return match.group(1), match.group(2), int(match.group(3))

    html_url = item.get("html_url")
    if html_url:
        match = _PR_HTML_REF_RE.match(str(html_url))
        if match:
            return match.group(1), match.group(2), int(match.group(3))
    return None


_PR_DETAIL_FIELDS = """
      createdAt
      additions
      deletions
      author { login }
      reviews(first: 20) {
        nodes {
          submittedAt
          state
          author { __typename login }
        }
      }
"""


def _build_pr_detail_query(
    refs: List[Tuple[str, str, int]],
) -> Tuple[str, Dict[str, Any]]:
    """Build one parameterized GraphQL query covering ``refs`` via aliases."""
    variable_defs: List[str] = []
    fields: List[str] = []
    variables: Dict[str, Any] = {}
    for index, (owner, repo, number) in enumerate(refs):
        variable_defs.extend([
            f"$o{index}: String!",
            f"$r{index}: String!",
            f"$n{index}: Int!",
        ])
        variables[f"o{index}"] = owner
        variables[f"r{index}"] = repo
        variables[f"n{index}"] = number
        fields.append(
            f"  pr{index}: repository(owner: $o{index}, name: $r{index}) {{\n"
            f"    pullRequest(number: $n{index}) {{{_PR_DETAIL_FIELDS}    }}\n"
            "  }"
        )
    query = f"query({', '.join(variable_defs)}) {{\n" + "\n".join(fields) + "\n}"
    return query, variables


def _is_graphql_rate_limited(payload: Dict[str, Any]) -> bool:
    """Return True when a GraphQL 200 response only reports a rate limit."""
    if payload.get("data"):
        return False
    errors = payload.get("errors") or []
    if not isinstance(errors, list):
        return False
    for err in errors:
        if not isinstance(err, dict):
            continue
        if str(err.get("type") or "").upper() == "RATE_LIMITED":
            return True
    return False


def _extract_pr_details(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Collect every non-null ``pullRequest`` object from a GraphQL payload.

    Partial failures are normal: GitHub returns ``null`` for aliases it could
    not resolve (e.g. a PR the token cannot see) alongside the resolved ones,
    so null aliases are skipped rather than treated as fatal.
    """
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        return []
    details: List[Dict[str, Any]] = []
    for value in data.values():
        if not isinstance(value, dict):
            continue
        pr = value.get("pullRequest")
        if isinstance(pr, dict):
            details.append(pr)
    return details


def fetch_pr_details_graphql(
    pr_items: List[PullRequestItem], headers: Headers, batch_size: int = 25,
) -> List[Dict[str, Any]]:
    """Fetch PR size (additions/deletions) and first-review data via GraphQL.

    PRs are looked up in batches of ``batch_size`` through a single
    parameterized query per batch, which keeps the API cost at one request per
    25 PRs instead of two REST calls per PR.

    GraphQL is optional: any failure (404/401/non-rate-limit 403, exhausted
    retries, unreadable payload) logs a warning and returns whatever was
    already collected so the rest of the run still succeeds.
    """
    if not pr_items:
        return []

    refs: List[Tuple[str, str, int]] = []
    seen: set = set()
    for item in pr_items:
        ref = _parse_pr_ref(item)
        if ref is not None and ref not in seen:
            seen.add(ref)
            refs.append(ref)

    if not refs:
        return []

    info(f"  Fetching PR size & review details ({len(refs)} PRs via GraphQL) ...")

    url = _graphql_url()
    req_headers = {**headers, "Content-Type": "application/json"}
    details: List[Dict[str, Any]] = []
    stop = False

    for start in range(0, len(refs), batch_size):
        if stop:
            break
        batch = refs[start:start + batch_size]
        query, variables = _build_pr_detail_query(batch)
        payload: Optional[Dict[str, Any]] = None

        for attempt in range(1, config.max_retries + 1):
            try:
                resp = _http_post(
                    url,
                    json={"query": query, "variables": variables},
                    headers=req_headers,
                    timeout=config.request_timeout_seconds,
                )
            except requests.exceptions.Timeout:
                if attempt < config.max_retries:
                    time.sleep(min(2 ** (attempt - 1), 10))
                    continue
                warning(
                    "    Warning: GraphQL PR detail request timed out; "
                    "PR size and 1st review metrics may be incomplete."
                )
                stop = True
                break
            except requests.exceptions.ConnectionError as exc:
                _reset_session()
                if attempt < config.max_retries:
                    time.sleep(min(2 ** (attempt - 1), 10))
                    continue
                warning(
                    f"    Warning: GraphQL connection error; PR size and 1st review "
                    f"metrics may be incomplete: {exc}"
                )
                stop = True
                break
            except requests.exceptions.RequestException as exc:
                if attempt < config.max_retries:
                    time.sleep(min(2 ** (attempt - 1), 10))
                    continue
                warning(
                    f"    Warning: GraphQL request failed; PR size and 1st review "
                    f"metrics may be incomplete: {exc}"
                )
                stop = True
                break

            if _is_rate_limit_response(resp):
                if attempt < config.max_retries:
                    _handle_rate_limit(resp, attempt, config.max_retries)
                    continue
                warning(
                    "    Warning: GraphQL rate limit exhausted; PR size and 1st review "
                    "metrics may be incomplete."
                )
                stop = True
                break

            if resp.status_code in _TRANSIENT_STATUS_CODES:
                if attempt < config.max_retries:
                    time.sleep(min(2 ** (attempt - 1), 10))
                    continue
                warning(
                    f"    Warning: GraphQL endpoint returned HTTP {resp.status_code}; "
                    "PR size and 1st review metrics may be incomplete."
                )
                stop = True
                break

            if resp.status_code != 200:
                warning(
                    f"    Warning: GraphQL endpoint unavailable (HTTP {resp.status_code}); "
                    "skipping PR size and 1st review lookups (those columns show N/A)."
                )
                stop = True
                break

            try:
                data = resp.json()
            except ValueError:
                data = None
            if not isinstance(data, dict):
                warning(
                    "    Warning: GraphQL endpoint returned an unreadable response; "
                    "skipping PR size and 1st review lookups (those columns show N/A)."
                )
                stop = True
                break

            # GitHub reports quota exhaustion as HTTP 200 with errors.
            if _is_graphql_rate_limited(data):
                if attempt < config.max_retries:
                    _handle_rate_limit(resp, attempt, config.max_retries)
                    continue
                warning(
                    "    Warning: GraphQL rate limit exhausted; PR size and 1st review "
                    "metrics may be incomplete."
                )
                stop = True
                break

            payload = data
            break

        if payload is None:
            continue
        details.extend(_extract_pr_details(payload))

    return details


