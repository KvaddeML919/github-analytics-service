"""Pure computation functions for deriving stats from GitHub data."""

import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from config import MYT


def parse_iso(ts: str) -> datetime:
    """Parse an ISO-8601 timestamp (with trailing ``Z`` or offset) into an aware datetime."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _commit_author_date(item: Dict[str, Any]) -> Optional[date]:
    """Extract the author date from a commit item, converted to MYT.

    Returns None if the date field is missing or malformed.
    """
    date_str = item.get("commit", {}).get("author", {}).get("date")
    if not date_str:
        return None
    try:
        return parse_iso(date_str).astimezone(MYT).date()
    except (ValueError, TypeError, AttributeError):
        return None


def _merge_durations_hours(merged_items: List[Dict[str, Any]]) -> List[float]:
    """Collect non-negative merge durations (in hours) from fetched PR items.

    Falls back to ``closed_at`` when ``merged_at`` is missing, and skips any
    item whose timestamps are absent or malformed.
    """
    durations: List[float] = []
    for item in merged_items:
        created_at = item.get("created_at")
        if not created_at:
            continue
        merged_at = (item.get("pull_request") or {}).get("merged_at")
        if not merged_at:
            merged_at = item.get("closed_at")
        if not merged_at:
            continue
        try:
            created = parse_iso(created_at)
            merged = parse_iso(merged_at)
        except (ValueError, TypeError, AttributeError):
            continue
        hours = (merged - created).total_seconds() / 3600
        if hours >= 0:
            durations.append(hours)
    return durations


def compute_avg_merge_hours(merged_items: List[Dict[str, Any]]) -> Optional[float]:
    """Average hours from PR creation to merge, based on fetched items."""
    durations = _merge_durations_hours(merged_items)
    return round(sum(durations) / len(durations), 1) if durations else None


def compute_median_merge_hours(merged_items: List[Dict[str, Any]]) -> Optional[float]:
    """Median hours from PR creation to merge, based on fetched items.

    Unlike the mean, the median is not dragged upward by a handful of PRs
    that sat open for weeks.
    """
    durations = _merge_durations_hours(merged_items)
    return round(statistics.median(durations), 1) if durations else None


def _is_non_negative_int(value: Any) -> bool:
    """Return True for real ``int`` values ``>= 0`` (booleans excluded)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def compute_median_pr_size(pr_details: List[Dict[str, Any]]) -> Optional[int]:
    """Median PR size in changed lines (additions + deletions).

    The median keeps one giant refactor from making a team look like it writes
    enormous PRs. PRs whose GraphQL counts are missing or malformed are skipped;
    ``None`` means "cannot be calculated".
    """
    sizes: List[int] = []
    for pr in pr_details or []:
        if not isinstance(pr, dict):
            continue
        additions = pr.get("additions")
        deletions = pr.get("deletions")
        if not _is_non_negative_int(additions) or not _is_non_negative_int(deletions):
            continue
        sizes.append(additions + deletions)
    return int(round(statistics.median(sizes))) if sizes else None


def compute_median_first_review_hours(pr_details: List[Dict[str, Any]]) -> Optional[float]:
    """Median hours from PR creation to the first human peer review.

    Bots, self-reviews, and pending (unsubmitted) reviews are ignored, and the
    earliest valid review per PR is used so review order does not matter.
    """
    first_review_hours: List[float] = []

    for pr in pr_details or []:
        if not isinstance(pr, dict):
            continue
        created_at = pr.get("createdAt")
        if not isinstance(created_at, str) or not created_at:
            continue
        try:
            created = parse_iso(created_at)
        except (ValueError, TypeError, AttributeError):
            continue

        pr_author = ((pr.get("author") or {}).get("login") or "").lower()

        reviews = pr.get("reviews")
        review_nodes = (reviews or {}).get("nodes") if isinstance(reviews, dict) else None

        valid_hours: List[float] = []
        for review in review_nodes or []:
            if not isinstance(review, dict):
                continue
            if review.get("state") == "PENDING":
                continue

            submitted_at = review.get("submittedAt")
            if not isinstance(submitted_at, str) or not submitted_at:
                continue

            reviewer = review.get("author") or {}
            if not isinstance(reviewer, dict):
                continue
            if reviewer.get("__typename") == "Bot":
                continue

            reviewer_login = (reviewer.get("login") or "").lower()
            if not reviewer_login or reviewer_login.endswith("[bot]"):
                continue
            if pr_author and reviewer_login == pr_author:
                continue

            try:
                submitted = parse_iso(submitted_at)
            except (ValueError, TypeError, AttributeError):
                continue

            hours = (submitted - created).total_seconds() / 3600
            if hours >= 0:
                valid_hours.append(hours)

        if valid_hours:
            first_review_hours.append(min(valid_hours))

    return round(statistics.median(first_review_hours), 1) if first_review_hours else None


def compute_coding_day_stats(
    commit_items: List[Dict[str, Any]], start_date: date, end_date: date,
) -> Tuple[Optional[float], int]:
    """Return (avg_coding_days_per_week, total_coding_days).

    avg_coding_days_per_week follows Flow's definition: all days
    (including weekends) count, merge commits are excluded, zero-commit
    weeks are excluded, partial weeks use Flow's normalization.

    total_coding_days is the raw count of unique days with at least one
    non-merge commit (used to derive commits-per-coding-day).
    """
    coding_dates: Set[date] = set()
    for item in commit_items:
        if len(item.get("parents", [])) > 1:
            continue
        dt = _commit_author_date(item)
        if dt and start_date <= dt <= end_date:
            coding_dates.add(dt)

    if not coding_dates:
        return None, 0

    period_days_by_week: Dict[Tuple[int, int], int] = defaultdict(int)
    current = start_date
    while current <= end_date:
        period_days_by_week[current.isocalendar()[:2]] += 1
        current += timedelta(days=1)

    coding_days_by_week: Dict[Tuple[int, int], Set[date]] = defaultdict(set)
    for d in coding_dates:
        coding_days_by_week[d.isocalendar()[:2]].add(d)

    active_weeks = set(coding_days_by_week.keys())
    total_coding_days = sum(len(days) for days in coding_days_by_week.values())
    total_days = sum(period_days_by_week[wk] for wk in active_weeks)

    if total_days == 0:
        return None, 0

    avg = (total_coding_days / total_days) * min(7, total_days)
    return round(avg, 1), total_coding_days


def compute_active_weeks(
    commit_items: List[Dict[str, Any]], start_date: date, end_date: date,
) -> Tuple[int, int]:
    """Return (active_weeks, total_weeks) for the window.

    Weeks are ISO calendar weeks keyed by ``(year, week)``, the same grouping
    ``compute_coding_day_stats`` uses. A week is active when it contains at
    least one non-merge commit whose author date (in MYT) falls in the window.
    ``total_weeks`` counts every ISO week the window touches, so a 30-day
    window is typically five weeks.
    """
    if start_date > end_date:
        return 0, 0

    total_weeks: Set[Tuple[int, int]] = set()
    current = start_date
    while current <= end_date:
        total_weeks.add(current.isocalendar()[:2])
        current += timedelta(days=1)

    active_weeks: Set[Tuple[int, int]] = set()
    for item in commit_items:
        if len(item.get("parents", [])) > 1:
            continue
        dt = _commit_author_date(item)
        if dt and start_date <= dt <= end_date:
            active_weeks.add(dt.isocalendar()[:2])

    return len(active_weeks), len(total_weeks)


def compute_weekend_commits(
    commit_items: List[Dict[str, Any]], start_date: date, end_date: date,
) -> Tuple[int, float]:
    """Return non-merge weekend commit count and average per weekend in MYT."""
    weekend_commit_count = 0
    for item in commit_items:
        if len(item.get("parents", [])) > 1:
            continue
        dt = _commit_author_date(item)
        if dt and start_date <= dt <= end_date and dt.weekday() >= 5:
            weekend_commit_count += 1

    weekends = 0
    current = start_date
    while current <= end_date:
        if current.weekday() == 5:
            weekends += 1
        current += timedelta(days=1)
    weekends = max(weekends, 1)

    avg = round(weekend_commit_count / weekends, 2) if weekend_commit_count else 0.0
    return weekend_commit_count, avg


def count_active_repos(commit_items: List[Dict[str, Any]]) -> int:
    """Count distinct repositories the user committed to."""
    return len({
        item.get("repository", {}).get("full_name")
        for item in commit_items
        if item.get("repository", {}).get("full_name")
    })


def count_working_days(start_date: date, end_date: date) -> int:
    """Count weekdays (Mon-Fri) between two dates, inclusive."""
    days = 0
    current = start_date
    while current <= end_date:
        if current.weekday() < 5:
            days += 1
        current += timedelta(days=1)
    return days
