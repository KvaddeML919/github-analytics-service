import os
import tempfile
import time
import unittest
from collections import OrderedDict
from datetime import date
from datetime import datetime
from unittest.mock import patch

import requests
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

import github_api
import github_stats
from metrics import compute_avg_merge_hours
from metrics import compute_active_weeks, compute_median_merge_hours
from metrics import compute_coding_day_stats, compute_weekend_commits
from metrics import compute_median_pr_size, compute_median_first_review_hours
from output import COLUMNS
from output import COLUMN_NUMBER_FORMATS, TEAM_AVG_KEYS, TEAM_TOTAL_KEYS
from output import compute_team_averages, compute_team_totals
from output import print_console_tables


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self.payload = payload or {}

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class SearchRegressionTests(unittest.TestCase):
    def test_search_results_stop_at_configured_limit_with_warning(self):
        pages = []

        def fake_get(_url, params, **_kwargs):
            pages.append(params["page"])
            first_id = (params["page"] - 1) * 2
            items = [{"id": first_id + offset} for offset in range(2)]
            return FakeResponse(payload={"total_count": 5, "items": items})

        with (
            patch.object(github_api.config, "search_results_per_page", 2),
            patch.object(github_api.config, "github_search_results_limit", 4),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api, "delay"),
            patch.object(github_api, "warning") as warning,
        ):
            total, items = github_api._search_all_items("/search/issues", "test", {})

        self.assertEqual(total, 5)
        self.assertEqual(len(items), 4)
        self.assertEqual(pages, [1, 2])
        warning.assert_called_once()

    def test_search_validation_error_is_not_reported_as_zero(self):
        with patch.object(
            github_api.requests, "get", return_value=FakeResponse(status_code=422)
        ):
            with self.assertRaises(requests.HTTPError):
                github_api._search_request("https://api.github.com/search/issues", {}, {})

    def test_paginated_search_validation_error_is_not_reported_as_empty(self):
        with patch.object(
            github_api.requests, "get", return_value=FakeResponse(status_code=422)
        ):
            with self.assertRaises(requests.HTTPError):
                github_api._search_all_items("/search/issues", "test", {})

    def test_exhausted_rate_limit_is_not_reported_as_zero(self):
        with (
            patch.object(github_api.config, "max_retries", 1),
            patch.object(github_api, "_handle_rate_limit"),
            patch.object(
                github_api.requests, "get", return_value=FakeResponse(status_code=403)
            ),
        ):
            with self.assertRaises(requests.HTTPError):
                github_api._search_request("https://api.github.com/search/issues", {}, {})

    def test_pr_branch_commits_warn_on_250_commit_cap(self):
        def fake_get(_url, params, **_kwargs):
            page = params["page"]
            # GitHub caps this endpoint at 250 regardless of what the PR
            # actually contains, so page 3 comes back short even though
            # there would be more commits on a real oversized PR.
            if page == 3:
                commits = [{"sha": f"sha-{i}", "author": {"login": "alice"}} for i in range(50)]
            else:
                commits = [{"sha": f"sha-{page}-{i}", "author": {"login": "alice"}} for i in range(100)]
            return FakeResponse(payload=commits)

        pr_items = [{
            "pull_request": {
                "url": "https://api.github.com/repos/acme/repo/pulls/1",
            },
        }]
        with (
            patch.object(github_api.config, "pr_branch_workers", 1),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api, "info"),
            patch.object(github_api, "warning") as warning,
        ):
            commits = github_api.fetch_pr_branch_commits(pr_items, {}, "alice")

        self.assertEqual(len(commits), 250)
        self.assertTrue(
            any("250-commit limit" in call.args[0] for call in warning.call_args_list)
        )

    def test_pr_branch_commits_skip_unlinked_author(self):
        def fake_get(_url, params, **_kwargs):
            commits = [
                {"sha": "sha-mine", "author": {"login": "alice"}},
                {"sha": "sha-unlinked", "author": None},
                {"sha": "sha-other", "author": {"login": "bob"}},
            ]
            return FakeResponse(payload=commits)

        pr_items = [{
            "pull_request": {
                "url": "https://api.github.com/repos/acme/repo/pulls/1",
            },
        }]
        with (
            patch.object(github_api.config, "commits_per_page", 100),
            patch.object(github_api.config, "pr_branch_workers", 1),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api, "info"),
        ):
            commits = github_api.fetch_pr_branch_commits(pr_items, {}, "alice")

        self.assertEqual([commit["sha"] for commit in commits], ["sha-mine"])

    def test_pr_branch_commits_are_fully_paginated(self):
        pages = []

        def fake_get(_url, params, **_kwargs):
            page = params["page"]
            pages.append(page)
            start = (page - 1) * 2
            commits = [
                {"sha": f"sha-{index}", "author": {"login": "alice"}}
                for index in range(start, min(start + 2, 3))
            ]
            return FakeResponse(payload=commits)

        pr_items = [{
            "pull_request": {
                "url": "https://api.github.com/repos/acme/repo/pulls/1",
            },
        }]
        with (
            patch.object(github_api.config, "commits_per_page", 2),
            patch.object(github_api.config, "pr_branch_workers", 1),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api, "info"),
        ):
            commits = github_api.fetch_pr_branch_commits(pr_items, {}, "alice")

        self.assertEqual(pages, [1, 2])
        self.assertEqual([commit["sha"] for commit in commits], ["sha-0", "sha-1", "sha-2"])


class TokenPromptTests(unittest.TestCase):
    def test_interactive_token_prompt_does_not_echo_secret(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("builtins.input", side_effect=AssertionError("input must not be used")),
            patch("github_stats.getpass.getpass", return_value="test-token"),
        ):
            token = github_stats.get_token("default", use_legacy_token=False)

        self.assertEqual(token, "test-token")


class WeekendCommitMetricTests(unittest.TestCase):
    def test_weekend_count_excludes_merge_commits(self):
        commit_items = [
            {
                "commit": {"author": {"date": "2026-10-03T09:00:00+08:00"}},
                "parents": [{"sha": "parent-1"}],
            },
            {
                "commit": {"author": {"date": "2026-10-04T09:00:00+08:00"}},
                "parents": [{"sha": "parent-1"}, {"sha": "parent-2"}],
            },
            {
                "commit": {"author": {"date": "2026-10-02T09:00:00+08:00"}},
                "parents": [{"sha": "parent-1"}],
            },
        ]

        count, average = compute_weekend_commits(
            commit_items, date(2026, 10, 3), date(2026, 10, 4),
        )

        self.assertEqual(count, 1)
        self.assertEqual(average, 1.0)

    def test_console_header_uses_full_weekend_commits_label(self):
        with patch("output.info") as info:
            print_console_tables([])

        output_lines = [call.args[0] for call in info.call_args_list]
        self.assertTrue(any("Weekend Commits" in line for line in output_lines))


class MalformedCommitDateTests(unittest.TestCase):
    def test_malformed_author_date_is_skipped_not_raised(self):
        commit_items = [
            {
                "commit": {"author": {"date": "not-a-real-timestamp"}},
                "parents": [{"sha": "parent-1"}],
            },
            {
                "commit": {"author": {"date": "2026-10-02T09:00:00+08:00"}},
                "parents": [{"sha": "parent-1"}],
            },
        ]

        avg, total_coding_days = compute_coding_day_stats(
            commit_items, date(2026, 9, 28), date(2026, 10, 4),
        )

        self.assertEqual(total_coding_days, 1)
        self.assertIsNotNone(avg)

    def test_non_string_author_date_is_skipped_not_raised(self):
        commit_items = [
            {
                "commit": {"author": {"date": 12345}},
                "parents": [{"sha": "parent-1"}],
            },
            {
                "commit": {"author": {"date": "2026-10-02T09:00:00+08:00"}},
                "parents": [{"sha": "parent-1"}],
            },
        ]

        avg, total_coding_days = compute_coding_day_stats(
            commit_items, date(2026, 9, 28), date(2026, 10, 4),
        )

        self.assertEqual(total_coding_days, 1)
        self.assertIsNotNone(avg)


class DuplicateUsernameTests(unittest.TestCase):
    def test_dedupe_usernames_preserves_order_and_removes_repeats(self):
        result = github_stats._dedupe_usernames(["alice", "bob", "alice", "carol", "bob"])
        self.assertEqual(result, ["alice", "bob", "carol"])


class HeaderedFakeResponse:
    """FakeResponse variant that carries headers/text like a real response."""

    def __init__(self, status_code=200, headers=None, payload=None, text=None):
        self.status_code = status_code
        self.headers = headers or {}
        self.payload = payload if payload is not None else {}
        self.text = text if text is not None else ""

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class RateLimitAndRetryRegressionTests(unittest.TestCase):
    def test_handle_rate_limit_respects_retry_after_header(self):
        resp = HeaderedFakeResponse(
            status_code=429,
            headers={
                "Retry-After": "42",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(time.time()) + 900),
            },
            payload={"message": "API rate limit exceeded"},
        )

        with (
            patch.object(github_api, "MAX_RATE_LIMIT_WAIT", 120),
            patch.object(github_api.time, "sleep") as sleep,
            patch.object(github_api, "info"),
        ):
            wait = github_api._handle_rate_limit(resp, 1, 3)

        self.assertEqual(wait, 42)
        sleep.assert_called_once_with(42)

    def test_handle_rate_limit_uses_exponential_backoff_for_secondary_limit(self):
        # Secondary limit: quota remains (17/30) and the reset window is near,
        # so neither Retry-After nor reset should drive the wait time.
        resp = HeaderedFakeResponse(
            status_code=403,
            headers={
                "X-RateLimit-Remaining": "17",
                "X-RateLimit-Limit": "30",
                "X-RateLimit-Reset": str(int(time.time()) + 30),
            },
            payload={"message": "You have exceeded a secondary rate limit"},
        )

        waits = []
        with (
            patch.object(github_api, "MAX_RATE_LIMIT_WAIT", 120),
            patch.object(github_api.time, "sleep"),
            patch.object(github_api, "info"),
        ):
            for attempt in (1, 2, 3):
                waits.append(github_api._handle_rate_limit(resp, attempt, 5))

        self.assertEqual(waits, [15, 30, 60])

    def test_handle_rate_limit_uses_reset_header_for_primary_limit(self):
        fixed_now = 1_700_000_000
        resp = HeaderedFakeResponse(
            status_code=403,
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Limit": "60",
                "X-RateLimit-Reset": str(fixed_now + 50),
            },
            payload={"message": "API rate limit exceeded"},
        )

        with (
            patch.object(github_api, "MAX_RATE_LIMIT_WAIT", 120),
            patch.object(github_api.time, "sleep") as sleep,
            patch.object(github_api.time, "time", return_value=fixed_now),
            patch.object(github_api, "info"),
        ):
            wait = github_api._handle_rate_limit(resp, 1, 3)

        # Reset + 1s buffer so the quota window has definitely rolled over.
        self.assertEqual(wait, 51)
        sleep.assert_called_once_with(51)

    def test_search_request_retries_on_429_and_succeeds(self):
        responses = [
            HeaderedFakeResponse(
                status_code=429,
                headers={"Retry-After": "1"},
                payload={"message": "API rate limit exceeded"},
            ),
            FakeResponse(payload={"total_count": 2, "items": [{"id": 1}, {"id": 2}]}),
        ]

        def fake_get(*_args, **_kwargs):
            return responses.pop(0)

        with (
            patch.object(github_api.config, "max_retries", 3),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api.time, "sleep") as sleep,
            patch.object(github_api, "info"),
        ):
            total, items = github_api._search_request(
                "https://api.github.com/search/issues", {}, {}
            )

        self.assertEqual(total, 2)
        self.assertEqual([item["id"] for item in items], [1, 2])
        sleep.assert_called_once_with(1)

    def test_search_request_does_not_sleep_on_non_rate_limit_403(self):
        resp = HeaderedFakeResponse(
            status_code=403,
            headers={"X-RateLimit-Remaining": "25", "X-RateLimit-Limit": "30"},
            payload={"message": "Resource not accessible by personal access token"},
        )

        with (
            patch.object(github_api.config, "max_retries", 3),
            patch.object(github_api.requests, "get", return_value=resp),
            patch.object(github_api, "_handle_rate_limit") as handle_rate_limit,
            patch.object(github_api.time, "sleep") as sleep,
            patch.object(github_api, "error"),
        ):
            with self.assertRaises(requests.HTTPError):
                github_api._search_request(
                    "https://api.github.com/search/issues", {}, {}
                )

        handle_rate_limit.assert_not_called()
        sleep.assert_not_called()

    def test_pr_branch_commits_retries_on_connection_error_and_recovers(self):
        page_commits = [{"sha": "sha-1", "author": {"login": "alice"}}]
        calls = {"count": 0}

        def fake_get(*_args, **_kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise requests.exceptions.ConnectionError(
                    ConnectionResetError(54, "Connection reset by peer")
                )
            return FakeResponse(payload=page_commits)

        pr_items = [{
            "pull_request": {
                "url": "https://api.github.com/repos/acme/repo/pulls/7",
            },
        }]
        with (
            patch.object(github_api.config, "max_retries", 3),
            patch.object(github_api.config, "pr_branch_workers", 1),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api.time, "sleep"),
            patch.object(github_api, "info"),
            patch.object(github_api, "warning") as warning,
        ):
            commits = github_api.fetch_pr_branch_commits(pr_items, {}, "alice")

        self.assertEqual([commit["sha"] for commit in commits], ["sha-1"])
        self.assertEqual(calls["count"], 2)
        warning.assert_not_called()

    def test_pr_branch_commits_retries_on_rate_limit_and_5xx(self):
        page_commits = [{"sha": "sha-1", "author": {"login": "alice"}}]
        responses = [
            HeaderedFakeResponse(
                status_code=429,
                headers={"Retry-After": "1"},
                payload={"message": "API rate limit exceeded"},
            ),
            HeaderedFakeResponse(status_code=502, payload={}),
            FakeResponse(payload=page_commits),
        ]

        def fake_get(*_args, **_kwargs):
            return responses.pop(0)

        pr_items = [{
            "pull_request": {
                "url": "https://api.github.com/repos/acme/repo/pulls/7",
            },
        }]
        with (
            patch.object(github_api.config, "max_retries", 3),
            patch.object(github_api.config, "pr_branch_workers", 1),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api.time, "sleep"),
            patch.object(github_api, "info"),
            patch.object(github_api, "warning") as warning,
        ):
            commits = github_api.fetch_pr_branch_commits(pr_items, {}, "alice")

        self.assertEqual([commit["sha"] for commit in commits], ["sha-1"])
        self.assertEqual(responses, [])
        warning.assert_not_called()

    def test_pr_branch_commits_warning_includes_pr_number(self):
        pr_items = [{
            "pull_request": {
                "url": "https://api.github.com/repos/acme/repo/pulls/42",
            },
        }]

        # Permanent failure (non-rate-limit 403) names the PR.
        forbidden = HeaderedFakeResponse(
            status_code=403,
            headers={"X-RateLimit-Remaining": "25", "X-RateLimit-Limit": "30"},
            payload={"message": "Resource not accessible by personal access token"},
        )
        with (
            patch.object(github_api.config, "pr_branch_workers", 1),
            patch.object(github_api.requests, "get", return_value=forbidden),
            patch.object(github_api.time, "sleep"),
            patch.object(github_api, "info"),
            patch.object(github_api, "warning") as warning,
        ):
            commits = github_api.fetch_pr_branch_commits(pr_items, {}, "alice")

        self.assertEqual(commits, [])
        failure_messages = [call.args[0] for call in warning.call_args_list]
        self.assertTrue(
            any("acme/repo#42" in message for message in failure_messages),
            failure_messages,
        )

        # 250-commit cap warning also names the PR.
        def fake_get(_url, params, **_kwargs):
            page = params["page"]
            if page == 3:
                commits_on_page = [
                    {"sha": f"sha-{page}-{i}", "author": {"login": "alice"}}
                    for i in range(50)
                ]
            else:
                commits_on_page = [
                    {"sha": f"sha-{page}-{i}", "author": {"login": "alice"}}
                    for i in range(100)
                ]
            return FakeResponse(payload=commits_on_page)

        with (
            patch.object(github_api.config, "pr_branch_workers", 1),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api.time, "sleep"),
            patch.object(github_api, "info"),
            patch.object(github_api, "warning") as warning,
        ):
            commits = github_api.fetch_pr_branch_commits(pr_items, {}, "alice")

        self.assertEqual(len(commits), 250)
        cap_messages = [call.args[0] for call in warning.call_args_list]
        self.assertTrue(
            any("acme/repo#42" in message for message in cap_messages),
            cap_messages,
        )


class BugfixRegressionTests(unittest.TestCase):
    """Regressions for the List A safe bugfixes."""

    @staticmethod
    def _commit(sha, author_date="2026-01-15T10:00:00+08:00", parents=None):
        return {
            "sha": sha,
            "commit": {"author": {"date": author_date}},
            "parents": parents if parents is not None else [{"sha": "parent-1"}],
        }

    @staticmethod
    def _user_row(username, commits=0):
        row = {key: 0 for _, key, _ in COLUMNS}
        row["username"] = username
        row["total_commits"] = commits
        row["avg_merge_time_hrs"] = None
        row["avg_coding_days_per_week"] = None
        return row

    def test_process_commits_deduplicates_duplicate_search_shas(self):
        commit_items = [
            self._commit("sha-a"),
            self._commit("sha-a"),
            self._commit("sha-b"),
        ]

        with patch.object(github_stats, "fetch_pr_branch_commits", return_value=[]):
            all_commits, total_count = github_stats._process_commits(
                [], [], [], [], commit_items, {}, "alice",
                datetime(2026, 1, 1), datetime(2026, 1, 31),
            )

        self.assertEqual([c["sha"] for c in all_commits], ["sha-a", "sha-b"])
        self.assertEqual(total_count, 2)

    def test_export_excel_deduplicates_team_members_and_sanitizes_sheet_title(self):
        results = [
            self._user_row("alice", commits=7),
            self._user_row("bob", commits=3),
        ]
        run_teams = OrderedDict([("Payments/Core:v1", ["alice", "alice", "bob"])])

        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            os.chdir(tmpdir)
            try:
                with patch.object(github_stats, "info"):
                    output_file = github_stats._export_excel(results, run_teams, "company-a")
                workbook = load_workbook(os.path.join(tmpdir, output_file))
            finally:
                os.chdir(original_cwd)

        self.assertEqual(workbook.sheetnames, ["Payments-Core-v1"])
        sheet = workbook["Payments-Core-v1"]

        usernames = [
            sheet.cell(row=row_idx, column=1).value
            for row_idx in range(2, sheet.max_row + 1)
        ]
        self.assertEqual(usernames.count("alice"), 1)
        self.assertEqual(usernames[:2], ["alice", "bob"])
        self.assertIn("TEAM AVERAGE", usernames)

        expected_ref = f"A1:{get_column_letter(len(COLUMNS))}{len(results) + 1}"
        self.assertEqual(sheet.auto_filter.ref, expected_ref)
        self.assertNotIn("TEAM AVERAGE", sheet.auto_filter.ref)

    def test_compute_avg_merge_hours_skips_missing_or_malformed_timestamps(self):
        merged_items = [
            # Missing created_at.
            {"pull_request": {"merged_at": "2026-01-01T05:00:00Z"}},
            # Non-string created_at.
            {"created_at": 12345, "pull_request": {"merged_at": "2026-01-01T05:00:00Z"}},
            # Malformed merged_at.
            {
                "created_at": "2026-01-01T00:00:00Z",
                "pull_request": {"merged_at": "not-a-timestamp"},
            },
            # Valid merged PR: 10 hours.
            {
                "created_at": "2026-01-01T00:00:00Z",
                "pull_request": {"merged_at": "2026-01-01T10:00:00Z"},
            },
            # closed_at fallback: 4 hours.
            {
                "created_at": "2026-01-01T00:00:00Z",
                "pull_request": {"merged_at": None},
                "closed_at": "2026-01-01T04:00:00Z",
            },
        ]

        self.assertEqual(compute_avg_merge_hours(merged_items), 7.0)
        self.assertIsNone(compute_avg_merge_hours([]))
        self.assertIsNone(compute_avg_merge_hours([{"created_at": 12345}]))

    def test_compute_user_metrics_clamps_merge_rate_to_100(self):
        metrics = github_stats._compute_user_metrics(
            pr_count=2, merged_count=5, merged_items=[], all_commit_items=[],
            total_commit_count=0, working_days=10,
            since=datetime(2026, 1, 1), end=datetime(2026, 1, 31),
            reviews_given=0, prs_commented=0,
        )
        self.assertEqual(metrics["merge_rate_pct"], 100.0)

        no_prs = github_stats._compute_user_metrics(
            pr_count=0, merged_count=0, merged_items=[], all_commit_items=[],
            total_commit_count=0, working_days=10,
            since=datetime(2026, 1, 1), end=datetime(2026, 1, 31),
            reviews_given=0, prs_commented=0,
        )
        self.assertEqual(no_prs["merge_rate_pct"], 0.0)

    def test_collect_api_data_queries_commits_one_day_earlier_for_myt_boundary(self):
        with (
            patch.object(github_stats, "get_pr_count", return_value=3) as pr_count,
            patch.object(github_stats, "get_merged_prs", return_value=(1, [])) as merged,
            patch.object(github_stats, "get_unmerged_prs", return_value=(0, [])),
            patch.object(github_stats, "get_commits_with_items", return_value=(0, [])) as commits,
            patch.object(github_stats, "get_reviews_given", return_value=0),
            patch.object(github_stats, "get_prs_commented_on", return_value=0),
            patch.object(github_stats, "get_old_merged_prs", return_value=(0, [])),
            patch.object(github_stats, "get_old_open_prs", return_value=(0, [])),
            patch.object(github_stats, "delay"),
            patch("builtins.print"),
        ):
            github_stats._collect_api_data(
                "alice", "2026-01-01", "2026-01-31", {}, "acme", 1, 1,
            )

        self.assertEqual(commits.call_args.args[1], "2025-12-31")
        self.assertEqual(pr_count.call_args.args[1], "2026-01-01")
        self.assertEqual(merged.call_args.args[1], "2026-01-01")


class ListBImprovementTests(unittest.TestCase):
    """Coverage for the List B improvements (median merge time, active weeks,
    TEAM TOTAL row, Excel number formats, and lazy date-range bisection)."""

    @staticmethod
    def _commit(sha, author_date="2026-01-15T10:00:00+08:00", parents=None):
        return {
            "sha": sha,
            "commit": {"author": {"date": author_date}},
            "parents": parents if parents is not None else [{"sha": "parent-1"}],
        }

    @staticmethod
    def _user_row(username, **overrides):
        row = {key: 0 for _, key, _ in COLUMNS}
        row.update({
            "username": username,
            "avg_merge_time_hrs": None,
            "median_merge_time_hrs": None,
            "avg_coding_days_per_week": None,
            "active_weeks": "",
        })
        row.update(overrides)
        return row

    def test_compute_median_merge_hours_resists_outliers(self):
        merged_items = [
            {
                "created_at": "2026-01-01T00:00:00Z",
                "pull_request": {"merged_at": "2026-01-01T02:00:00Z"},
            },
            {
                "created_at": "2026-01-01T00:00:00Z",
                "pull_request": {"merged_at": "2026-01-01T04:00:00Z"},
            },
            {
                "created_at": "2026-01-01T00:00:00Z",
                "pull_request": {"merged_at": "2026-01-01T06:00:00Z"},
            },
            {
                "created_at": "2026-01-01T00:00:00Z",
                "pull_request": {"merged_at": "2026-02-11T16:00:00Z"},
            },
        ]

        # One PR left open for 1,000 hours drags the mean far away while the
        # median stays representative of the typical PR.
        self.assertEqual(compute_avg_merge_hours(merged_items), 253.0)
        self.assertEqual(compute_median_merge_hours(merged_items), 5.0)

        # Empty and malformed input degrade to None instead of raising.
        self.assertIsNone(compute_median_merge_hours([]))
        self.assertIsNone(compute_median_merge_hours([{"created_at": 12345}]))
        self.assertIsNone(compute_median_merge_hours([
            {"pull_request": {"merged_at": "2026-01-01T05:00:00Z"}},
            {
                "created_at": "2026-01-01T00:00:00Z",
                "pull_request": {"merged_at": "not-a-timestamp"},
            },
        ]))

        # The closed_at fallback is honoured by the median too.
        fallback = [{
            "created_at": "2026-01-01T00:00:00Z",
            "pull_request": {"merged_at": None},
            "closed_at": "2026-01-01T04:00:00Z",
        }]
        self.assertEqual(compute_median_merge_hours(fallback), 4.0)

    def test_compute_active_weeks_counts_active_and_total_iso_weeks(self):
        # 2026-01-05..2026-02-01 spans ISO weeks 2, 3, 4, and 5.
        commit_items = [
            self._commit("sha-week-2", "2026-01-06T10:00:00+08:00"),
            self._commit("sha-week-4", "2026-01-20T10:00:00+08:00"),
            # A merge commit in an otherwise idle week is not activity.
            self._commit(
                "sha-merge", "2026-01-13T10:00:00+08:00",
                parents=[{"sha": "parent-1"}, {"sha": "parent-2"}],
            ),
            # Outside the window.
            self._commit("sha-outside", "2025-12-30T10:00:00+08:00"),
        ]

        self.assertEqual(
            compute_active_weeks(commit_items, date(2026, 1, 5), date(2026, 2, 1)),
            (2, 4),
        )
        self.assertEqual(
            compute_active_weeks([], date(2026, 1, 5), date(2026, 2, 1)),
            (0, 4),
        )
        # Inverted windows cannot be split into weeks.
        self.assertEqual(
            compute_active_weeks(commit_items, date(2026, 2, 1), date(2026, 1, 5)),
            (0, 0),
        )

    def test_compute_team_totals_sums_counts_and_weights_merge_rate(self):
        member_a = self._user_row(
            "alice",
            total_prs=1,
            merged_prs=1,
            merge_rate_pct=100.0,
            avg_merge_time_hrs=5.0,
            total_commits=10,
            weekend_commits=1,
            active_repos=3,
            reviews_given=4,
            prs_commented_on=2,
            active_weeks="3/4",
        )
        member_b = self._user_row(
            "bob",
            total_prs=99,
            merged_prs=50,
            # Unrounded per-member rate, so the naive average lands on 75.3.
            merge_rate_pct=50 / 99 * 100,
            avg_merge_time_hrs=15.0,
            total_commits=20,
            weekend_commits=2,
            active_repos=5,
            reviews_given=2,
            prs_commented_on=2,
            active_weeks="2/4",
        )

        totals = compute_team_totals([member_a, member_b])
        self.assertEqual(totals["username"], "TEAM TOTAL")
        self.assertEqual(totals["total_prs"], 100)
        self.assertEqual(totals["merged_prs"], 51)
        # 51 merged out of 100 PRs, not the average of 100% and 50.5%.
        self.assertEqual(totals["merge_rate_pct"], 51.0)
        self.assertEqual(totals["total_commits"], 30)
        self.assertEqual(totals["weekend_commits"], 3)
        self.assertEqual(totals["reviews_given"], 6)
        self.assertEqual(totals["prs_commented_on"], 4)
        # Non-total columns stay blank so the row is not misread as a member.
        self.assertEqual(totals["active_repos"], "")
        self.assertEqual(totals["avg_merge_time_hrs"], "")
        self.assertEqual(totals["active_weeks"], "")

        average = compute_team_averages([member_a, member_b])
        self.assertEqual(average["username"], "TEAM AVERAGE")
        self.assertEqual(average["merge_rate_pct"], 75.3)
        self.assertNotEqual(average["merge_rate_pct"], totals["merge_rate_pct"])

        self.assertEqual(compute_team_totals([]), {})

    def test_export_excel_writes_team_total_number_formats_and_new_columns(self):
        results = [
            self._user_row(
                "alice",
                total_prs=1200,
                prs_per_working_day=1.5,
                merged_prs=1150,
                merge_rate_pct=95.8,
                avg_merge_time_hrs=12.5,
                median_merge_time_hrs=8.0,
                total_commits=3400,
                commits_per_coding_day=2.5,
                avg_coding_days_per_week=4.5,
                active_weeks="12/14",
                weekend_commits=12,
                active_repos=7,
                reviews_given=21,
                prs_commented_on=9,
            ),
            self._user_row(
                "bob",
                total_prs=40,
                prs_per_working_day=0.5,
                merged_prs=30,
                merge_rate_pct=75.0,
                avg_merge_time_hrs=30.0,
                median_merge_time_hrs=18.0,
                total_commits=120,
                commits_per_coding_day=1.0,
                avg_coding_days_per_week=2.0,
                active_weeks="6/14",
                weekend_commits=1,
                active_repos=3,
                reviews_given=4,
                prs_commented_on=1,
            ),
        ]
        run_teams = OrderedDict([("Payments", ["alice", "bob"])])

        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            os.chdir(tmpdir)
            try:
                with patch.object(github_stats, "info"):
                    output_file = github_stats._export_excel(results, run_teams, "company-b")
                workbook = load_workbook(os.path.join(tmpdir, output_file))
            finally:
                os.chdir(original_cwd)

        sheet = workbook["Payments"]
        headers = [
            sheet.cell(row=1, column=col_idx).value
            for col_idx in range(1, len(COLUMNS) + 1)
        ]
        self.assertIn("Median Merge Time (hrs)", headers)
        self.assertIn("Active Weeks", headers)
        self.assertEqual(
            headers.index("Median Merge Time (hrs)"),
            headers.index("Avg Merge Time (hrs)") + 1,
        )
        self.assertEqual(
            headers.index("Active Weeks"),
            headers.index("Coding Days / Week") + 1,
        )

        key_col = {key: col_idx for col_idx, (_, key, _) in enumerate(COLUMNS, 1)}

        def value(row_idx, key):
            return sheet.cell(row=row_idx, column=key_col[key]).value

        def number_format(row_idx, key):
            return sheet.cell(row=row_idx, column=key_col[key]).number_format

        # Excel number formats are applied to numeric user cells.
        self.assertEqual(number_format(2, "total_prs"), "#,##0")
        self.assertEqual(number_format(2, "prs_per_working_day"), "0.00")
        self.assertEqual(number_format(2, "avg_merge_time_hrs"), "#,##0.0")
        self.assertEqual(number_format(2, "median_merge_time_hrs"), "#,##0.0")
        self.assertEqual(number_format(2, "avg_coding_days_per_week"), "0.0")
        self.assertEqual(value(2, "median_merge_time_hrs"), 8.0)
        # Active weeks is a text ratio, written verbatim.
        self.assertEqual(value(2, "active_weeks"), "12/14")

        rows_by_name = {}
        for row_idx in range(2, sheet.max_row + 1):
            name = sheet.cell(row=row_idx, column=1).value
            if name:
                rows_by_name.setdefault(name, row_idx)

        self.assertIn("TEAM TOTAL", rows_by_name)
        self.assertIn("TEAM AVERAGE", rows_by_name)
        total_row = rows_by_name["TEAM TOTAL"]
        avg_row = rows_by_name["TEAM AVERAGE"]
        self.assertEqual(total_row, len(results) + 3)
        self.assertEqual(avg_row, len(results) + 4)

        self.assertEqual(value(total_row, "total_prs"), 1240)
        self.assertEqual(value(total_row, "merged_prs"), 1180)
        self.assertEqual(value(total_row, "total_commits"), 3520)
        self.assertEqual(value(total_row, "reviews_given"), 25)
        # Volume-weighted: 1180 / 1240 = 95.2%, not the mean of 95.8% and 75%.
        self.assertEqual(value(total_row, "merge_rate_pct"), 95.2)
        self.assertEqual(number_format(total_row, "total_prs"), "#,##0")
        self.assertEqual(number_format(total_row, "merge_rate_pct"), "0.0")
        # Non-total columns stay blank (openpyxl round-trips "" as None).
        self.assertIn(value(total_row, "avg_merge_time_hrs"), ("", None))
        self.assertIn(value(total_row, "active_repos"), ("", None))

        self.assertEqual(number_format(avg_row, "median_merge_time_hrs"), "#,##0.0")
        self.assertEqual(number_format(avg_row, "avg_coding_days_per_week"), "0.0")

        expected_ref = f"A1:{get_column_letter(len(COLUMNS))}{len(results) + 1}"
        self.assertEqual(sheet.auto_filter.ref, expected_ref)
        self.assertNotIn("TEAM TOTAL", sheet.auto_filter.ref)
        self.assertNotIn("TEAM AVERAGE", sheet.auto_filter.ref)

    def test_search_all_items_sliced_bisects_when_over_limit_and_dedupes(self):
        # The full range exceeds the cap, both halves fit inside it, and item
        # "c" is (unrealistically) returned by both halves to exercise dedupe.
        items_by_range = {
            "2026-01-01..2026-01-04": ["a", "b", "c", "d", "e", "f"],
            "2026-01-01..2026-01-02": ["a", "b", "c"],
            "2026-01-03..2026-01-04": ["c", "d", "e", "f"],
        }
        calls = []

        def fake_get(_url, params, **_kwargs):
            rng = params["q"].split("created:", 1)[1]
            calls.append((rng, params["page"]))
            shas = items_by_range[rng]
            per_page = params["per_page"]
            start = (params["page"] - 1) * per_page
            items = [{"sha": sha} for sha in shas[start:start + per_page]]
            return FakeResponse(payload={"total_count": len(shas), "items": items})

        def query_builder(since, until):
            return f"type:pr author:alice org:acme created:{since}..{until}"

        with (
            patch.object(github_api.config, "search_results_per_page", 2),
            patch.object(github_api.config, "github_search_results_limit", 4),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api, "delay") as delay,
            patch.object(github_api, "warning") as warning,
            patch.object(github_api, "info") as info,
        ):
            total, items = github_api._search_all_items_sliced(
                "/search/issues", query_builder, "2026-01-01", "2026-01-04", {},
            )

        self.assertEqual(total, 6)
        self.assertEqual(
            [item["sha"] for item in items], ["a", "b", "c", "d", "e", "f"],
        )
        self.assertIn(("2026-01-01..2026-01-02", 1), calls)
        self.assertIn(("2026-01-03..2026-01-04", 1), calls)
        # The oversized full range is never paged past page 1.
        self.assertNotIn(("2026-01-01..2026-01-04", 2), calls)
        self.assertEqual(len(calls), 5)
        self.assertEqual(delay.call_count, 4)
        # Bisecting replaces the truncation warning entirely.
        warning.assert_not_called()
        self.assertTrue(
            any("splitting date range" in call.args[0] for call in info.call_args_list)
        )

    def test_search_all_items_sliced_no_extra_calls_when_within_limit(self):
        all_shas = ["a", "b", "c", "d"]
        calls = []

        def fake_get(_url, params, **_kwargs):
            calls.append((params["q"], params["page"]))
            per_page = params["per_page"]
            start = (params["page"] - 1) * per_page
            items = [{"sha": sha} for sha in all_shas[start:start + per_page]]
            return FakeResponse(payload={"total_count": len(all_shas), "items": items})

        def query_builder(since, until):
            return f"type:pr author:alice org:acme created:{since}..{until}"

        with (
            patch.object(github_api.config, "search_results_per_page", 2),
            patch.object(github_api.config, "github_search_results_limit", 4),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api, "delay"),
            patch.object(github_api, "warning") as warning,
            patch.object(github_api, "info") as info,
        ):
            total, items = github_api._search_all_items_sliced(
                "/search/issues", query_builder, "2026-01-01", "2026-01-04", {},
            )

        self.assertEqual(total, 4)
        self.assertEqual([item["sha"] for item in items], all_shas)
        # Exactly the same two paginated calls _search_all_items would make.
        self.assertEqual(
            calls,
            [
                ("type:pr author:alice org:acme created:2026-01-01..2026-01-04", 1),
                ("type:pr author:alice org:acme created:2026-01-01..2026-01-04", 2),
            ],
        )
        warning.assert_not_called()
        self.assertFalse(
            any("splitting date range" in call.args[0] for call in info.call_args_list)
        )

    def test_search_all_items_sliced_terminates_on_single_day_over_limit(self):
        pages = []

        def fake_get(_url, params, **_kwargs):
            pages.append(params["page"])
            per_page = params["per_page"]
            start = (params["page"] - 1) * per_page
            items = [{"sha": f"sha-{index}"} for index in range(start, start + per_page)]
            return FakeResponse(payload={"total_count": 6, "items": items})

        def query_builder(since, until):
            return f"type:pr author:alice org:acme created:{since}..{until}"

        with (
            patch.object(github_api.config, "search_results_per_page", 2),
            patch.object(github_api.config, "github_search_results_limit", 4),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api, "delay"),
            patch.object(github_api, "warning") as warning,
            patch.object(github_api, "info") as info,
        ):
            total, items = github_api._search_all_items_sliced(
                "/search/issues", query_builder, "2026-01-01", "2026-01-01", {},
            )

        # A one-day range cannot be split further, so it truncates and warns.
        self.assertEqual(total, 6)
        self.assertEqual(len(items), 4)
        self.assertEqual(pages, [1, 2])
        warning.assert_called_once()
        self.assertFalse(
            any("splitting date range" in call.args[0] for call in info.call_args_list)
        )

    def test_get_commits_with_items_supports_optional_until(self):
        calls = []

        def fake_get(_url, params, **_kwargs):
            calls.append(params["q"])
            return FakeResponse(payload={"total_count": 1, "items": [{"sha": "sha-1"}]})

        with (
            patch.object(github_api.config, "search_results_per_page", 100),
            patch.object(github_api.requests, "get", side_effect=fake_get),
            patch.object(github_api, "delay"),
            patch.object(github_api, "warning"),
        ):
            # Four-argument call keeps the open-ended query.
            total, items = github_api.get_commits_with_items(
                "alice", "2026-01-01", {}, "acme",
            )
            github_api.get_commits_with_items(
                "alice", "2026-01-01", {}, "acme", until="2026-01-31",
            )

        self.assertEqual(total, 1)
        self.assertEqual([item["sha"] for item in items], ["sha-1"])
        self.assertEqual(calls[0], "author:alice org:acme author-date:>=2026-01-01")
        self.assertEqual(calls[1], "author:alice org:acme author-date:2026-01-01..2026-01-31")


class ValidateTokenResponse:
    """Minimal requests.Response stand-in for validate_token tests."""

    def __init__(self, status_code=200, headers=None, payload=None, text=None):
        self.status_code = status_code
        self.headers = headers or {}
        self.payload = payload if payload is not None else {}
        self.text = text if text is not None else ""

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        return self.payload

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class ValidateTokenTests(unittest.TestCase):
    @staticmethod
    def _fake_get(responses):
        def fake_get(url, **_kwargs):
            for suffix, response in responses.items():
                if url.endswith(suffix):
                    return response
            raise AssertionError(f"unexpected URL: {url}")

        return fake_get

    def test_admin_org_and_write_org_satisfy_read_org_scope(self):
        for scopes in ("repo, admin:org", "repo, write:org"):
            with self.subTest(scopes=scopes):
                responses = {
                    "/user": ValidateTokenResponse(
                        headers={"X-OAuth-Scopes": scopes},
                        payload={"login": "alice"},
                    ),
                    "/orgs/acme/repos": ValidateTokenResponse(payload=[]),
                }

                with (
                    patch.object(github_stats.requests, "get", side_effect=self._fake_get(responses)),
                    patch.object(github_stats, "info") as info,
                    patch.object(github_stats, "warning") as warning,
                    patch.object(github_stats, "error") as error,
                ):
                    # No SystemExit means the scope check passed.
                    github_stats.validate_token("token", "acme", "https://api.github.com")

                info_lines = [call.args[0] for call in info.call_args_list]
                self.assertTrue(any("Token valid" in line for line in info_lines), info_lines)
                error.assert_not_called()
                warning.assert_not_called()

    def test_fine_grained_pat_without_oauth_scopes_header_succeeds(self):
        responses = {
            "/user": ValidateTokenResponse(payload={"login": "alice"}),
            "/orgs/acme/repos": ValidateTokenResponse(payload=[]),
        }

        with (
            patch.object(github_stats.requests, "get", side_effect=self._fake_get(responses)),
            patch.object(github_stats, "info") as info,
            patch.object(github_stats, "warning") as warning,
            patch.object(github_stats, "error") as error,
        ):
            github_stats.validate_token(
                "github_pat_abc123", "acme", "https://api.github.com"
            )

        info_lines = [call.args[0] for call in info.call_args_list]
        self.assertTrue(
            any("Fine-grained token detected" in line for line in info_lines), info_lines
        )
        self.assertTrue(any("Token valid" in line for line in info_lines), info_lines)
        error.assert_not_called()
        warning.assert_not_called()

    def test_org_403_without_sso_prints_github_message_and_not_sso_instructions(self):
        responses = {
            "/user": ValidateTokenResponse(
                headers={"X-OAuth-Scopes": "repo, read:org"},
                payload={"login": "alice"},
            ),
            "/orgs/acme/repos": ValidateTokenResponse(
                status_code=403,
                payload={"message": "Your IP address is not permitted to access this resource."},
            ),
        }

        with (
            patch.object(github_stats.requests, "get", side_effect=self._fake_get(responses)),
            patch.object(github_stats, "info"),
            patch.object(github_stats, "warning") as warning,
            patch.object(github_stats, "error") as error,
            patch("builtins.input", return_value="n"),
        ):
            with self.assertRaises(SystemExit) as raised:
                github_stats.validate_token("token", "acme", "https://api.github.com")

        self.assertEqual(raised.exception.code, 1)
        lines = [call.args[0] for call in warning.call_args_list]
        self.assertTrue(
            any("Your IP address is not permitted" in line for line in lines), lines
        )
        self.assertTrue(any("IP allow list" in line for line in lines), lines)
        self.assertFalse(any("Configure SSO" in line for line in lines), lines)
        error.assert_not_called()

    def test_org_403_with_sso_header_prints_sso_instructions(self):
        sso_url = "https://github.com/orgs/acme/sso?authorization_request=xyz"
        responses = {
            "/user": ValidateTokenResponse(
                headers={"X-OAuth-Scopes": "repo, read:org"},
                payload={"login": "alice"},
            ),
            "/orgs/acme/repos": ValidateTokenResponse(
                status_code=403,
                headers={"X-GitHub-SSO": f"required; url={sso_url}"},
                payload={"message": "Resource not accessible by integration"},
            ),
        }

        with (
            patch.object(github_stats.requests, "get", side_effect=self._fake_get(responses)),
            patch.object(github_stats, "info"),
            patch.object(github_stats, "warning") as warning,
            patch.object(github_stats, "error") as error,
            patch("builtins.input", return_value="n"),
        ):
            with self.assertRaises(SystemExit):
                github_stats.validate_token("token", "acme", "https://api.github.com")

        lines = [call.args[0] for call in warning.call_args_list]
        self.assertTrue(any("Configure SSO" in line for line in lines), lines)
        self.assertTrue(any(sso_url in line for line in lines), lines)
        error.assert_not_called()


class GraphQLPRMetricsTests(unittest.TestCase):
    """Coverage for median PR size and median first-review hours."""

    @staticmethod
    def _user_row(username, **overrides):
        row = {key: 0 for _, key, _ in COLUMNS}
        row.update({
            "username": username,
            "avg_merge_time_hrs": None,
            "median_merge_time_hrs": None,
            "median_pr_size": None,
            "median_first_review_hrs": None,
            "avg_coding_days_per_week": None,
            "active_weeks": "",
        })
        row.update(overrides)
        return row

    @staticmethod
    def _pr_item(owner, repo, number, kind="pulls"):
        return {
            "pull_request": {
                "url": f"https://api.github.com/repos/{owner}/{repo}/{kind}/{number}",
            },
        }

    # -- GraphQL endpoint derivation ------------------------------------

    def test_graphql_url_derives_github_com_and_ghes(self):
        with patch.object(github_api, "GITHUB_API", "https://api.github.com"):
            self.assertEqual(
                github_api._graphql_url(), "https://api.github.com/graphql",
            )

        with patch.object(github_api, "GITHUB_API", "https://api.github.com/"):
            self.assertEqual(
                github_api._graphql_url(), "https://api.github.com/graphql",
            )

        with patch.object(github_api, "GITHUB_API", "https://git-gen.ida.avast.com/api/v3"):
            self.assertEqual(
                github_api._graphql_url(),
                "https://git-gen.ida.avast.com/api/graphql",
            )

        with patch.object(github_api, "GITHUB_API", "https://git-gen.ida.avast.com/api/v3/"):
            self.assertEqual(
                github_api._graphql_url(),
                "https://git-gen.ida.avast.com/api/graphql",
            )

    # -- Pure metric computations ---------------------------------------

    def test_compute_median_pr_size_resists_outliers_and_skips_invalid(self):
        pr_details = [
            {"additions": 5, "deletions": 5},          # 10 lines
            {"additions": 40, "deletions": 10},        # 50 lines
            {"additions": 9000, "deletions": 1000},    # 10,000 lines
            {"additions": 10},                         # missing deletions
            {"additions": True, "deletions": 5},       # bool is not a size
            {"additions": -1, "deletions": 5},         # negative
            {"additions": "10", "deletions": 5},       # malformed
            "not-a-dict",
        ]

        # One giant PR drags the mean to 3,353 lines; the median stays at 50.
        self.assertEqual(compute_median_pr_size(pr_details), 50)
        self.assertIsNone(compute_median_pr_size([]))
        self.assertIsNone(compute_median_pr_size([{"additions": True, "deletions": 5}]))
        self.assertIsNone(compute_median_pr_size([{"additions": 0}]))
        # Zero-line PRs are valid and do count.
        self.assertEqual(
            compute_median_pr_size([
                {"additions": 0, "deletions": 0},
                {"additions": 0, "deletions": 0},
                {"additions": 30, "deletions": 0},
            ]),
            0,
        )

    def test_compute_median_first_review_hours_excludes_bots_self_and_pending(self):
        def review(login, submitted_at, state="COMMENTED", typename="User"):
            author = {"login": login, "__typename": typename} if login else None
            return {"author": author, "submittedAt": submitted_at, "state": state}

        pr_details = [
            {
                # PR A: only the human review at +4h counts; bot, [bot],
                # self-review and PENDING reviews are skipped.
                "createdAt": "2026-01-01T00:00:00Z",
                "author": {"login": "alice"},
                "reviews": {"nodes": [
                    review("dependabot", "2026-01-01T00:30:00Z", typename="Bot"),
                    review("renovate[bot]", "2026-01-01T00:40:00Z"),
                    review("Alice", "2026-01-01T00:50:00Z"),
                    review("carol", "2026-01-01T00:55:00Z", state="PENDING"),
                    None,
                    review("", "2026-01-01T01:00:00Z"),
                    review("dave", "2026-01-01T04:00:00Z"),
                    review("erin", "2026-01-01T10:00:00Z"),
                ]},
            },
            {
                # PR B: reviews arrive out of order; the earliest (2h) wins.
                "createdAt": "2026-01-02T00:00:00Z",
                "author": {"login": "bob"},
                "reviews": {"nodes": [
                    review("carol", "2026-01-02T10:00:00Z"),
                    review("dave", "2026-01-02T02:00:00Z"),
                ]},
            },
            {
                # PR C: nothing but bots/self/pending, so it contributes nothing.
                "createdAt": "2026-01-03T00:00:00Z",
                "author": {"login": "carol"},
                "reviews": {"nodes": [
                    review("ci-bot", "2026-01-03T01:00:00Z", typename="Bot"),
                    review("carol", "2026-01-03T02:00:00Z"),
                    review("dave", "2026-01-03T03:00:00Z", state="PENDING"),
                ]},
            },
            {
                # PR D: malformed creation time, so it is skipped entirely.
                "createdAt": "not-a-timestamp",
                "author": {"login": "dave"},
                "reviews": {"nodes": [review("erin", "2026-01-04T01:00:00Z")]},
            },
        ]

        # PR A = 4h, PR B = 2h -> median 3.0; the unusable PRs are excluded.
        self.assertEqual(compute_median_first_review_hours(pr_details), 3.0)
        self.assertIsNone(compute_median_first_review_hours([]))
        self.assertIsNone(compute_median_first_review_hours([
            {
                "createdAt": "2026-01-01T00:00:00Z",
                "author": {"login": "alice"},
                "reviews": {"nodes": [review("alice", "2026-01-01T01:00:00Z")]},
            },
        ]))

    # -- Batched GraphQL fetcher ----------------------------------------

    def test_fetch_pr_details_graphql_batches_and_handles_partial_errors(self):
        pr_items = [
            self._pr_item("acme", "repo", 1),
            {"html_url": "https://github.com/acme/repo/pull/2"},
            self._pr_item("acme", "other", 3, kind="issues"),
            # Duplicate of PR 1: must not become a fourth lookup.
            self._pr_item("acme", "repo", 1),
        ]
        calls = []

        def fake_post(url, json=None, headers=None, timeout=None):
            calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
            if len(calls) == 1:
                # pr1 could not be resolved: partial errors keep pr0.
                return FakeResponse(payload={
                    "data": {
                        "pr0": {"pullRequest": {
                            "createdAt": "2026-01-01T00:00:00Z",
                            "additions": 10,
                            "deletions": 2,
                        }},
                        "pr1": {"pullRequest": None},
                    },
                    "errors": [{"message": "Could not resolve to a node", "path": ["pr1"]}],
                })
            return FakeResponse(payload={
                "data": {"pr0": {"pullRequest": {"additions": 4, "deletions": 6}}},
            })

        with (
            patch.object(github_api, "GITHUB_API", "https://api.github.com"),
            patch.object(github_api.requests, "post", side_effect=fake_post),
            patch.object(github_api, "info") as info,
            patch.object(github_api, "warning") as warning,
        ):
            details = github_api.fetch_pr_details_graphql(
                pr_items, {"Authorization": "token abc"}, batch_size=2,
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["url"], "https://api.github.com/graphql")
        self.assertEqual(calls[0]["headers"]["Authorization"], "token abc")
        # First batch resolves PR 1 (REST) and PR 2 (HTML link).
        self.assertEqual(
            calls[0]["json"]["variables"],
            {"o0": "acme", "r0": "repo", "n0": 1, "o1": "acme", "r1": "repo", "n1": 2},
        )
        query = calls[0]["json"]["query"]
        self.assertIn("$o0: String!", query)
        self.assertIn("$n1: Int!", query)
        self.assertIn("pr1: repository(owner: $o1, name: $r1)", query)
        self.assertIn("reviews(first: 20)", query)
        # Second batch carries only the remaining PR.
        self.assertEqual(
            calls[1]["json"]["variables"], {"o0": "acme", "r0": "other", "n0": 3},
        )

        self.assertEqual([d["additions"] for d in details], [10, 4])
        self.assertEqual([d["deletions"] for d in details], [2, 6])
        warning.assert_not_called()
        # A single summary line, not one per PR.
        self.assertEqual(info.call_count, 1)
        self.assertIn("3 PRs via GraphQL", info.call_args.args[0])

        # No PR items at all: no HTTP call is attempted.
        calls.clear()
        with patch.object(github_api.requests, "post", side_effect=fake_post):
            self.assertEqual(github_api.fetch_pr_details_graphql([], {}), [])
        self.assertEqual(calls, [])

    def test_fetch_pr_details_graphql_retries_on_connection_error_and_rate_limit(self):
        pr_items = [self._pr_item("acme", "repo", 9)]
        responses = [
            requests.exceptions.ConnectionError(
                ConnectionResetError(54, "Connection reset by peer")
            ),
            HeaderedFakeResponse(
                status_code=429,
                headers={"Retry-After": "1"},
                payload={"message": "API rate limit exceeded"},
            ),
            FakeResponse(payload={
                "data": {"pr0": {"pullRequest": {"additions": 3, "deletions": 1}}},
            }),
        ]

        def fake_post(*_args, **_kwargs):
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with (
            patch.object(github_api, "GITHUB_API", "https://api.github.com"),
            patch.object(github_api.config, "max_retries", 3),
            patch.object(github_api.requests, "post", side_effect=fake_post),
            patch.object(github_api.time, "sleep") as sleep,
            patch.object(github_api, "_reset_session") as reset_session,
            patch.object(github_api, "info"),
            patch.object(github_api, "warning") as warning,
        ):
            details = github_api.fetch_pr_details_graphql(pr_items, {})

        self.assertEqual([d["additions"] for d in details], [3])
        self.assertEqual(responses, [])
        reset_session.assert_called_once()
        # Backoff after the connection error, then the Retry-After wait.
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 1])
        warning.assert_not_called()

    def test_fetch_pr_details_graphql_retries_on_http_200_rate_limit_error(self):
        pr_items = [self._pr_item("acme", "repo", 5)]
        responses = [
            HeaderedFakeResponse(payload={
                "data": None,
                "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}],
            }),
            FakeResponse(payload={
                "data": {"pr0": {"pullRequest": {"additions": 7, "deletions": 2}}},
            }),
        ]

        def fake_post(*_args, **_kwargs):
            return responses.pop(0)

        with (
            patch.object(github_api, "GITHUB_API", "https://api.github.com"),
            patch.object(github_api.config, "max_retries", 3),
            patch.object(github_api.requests, "post", side_effect=fake_post),
            patch.object(github_api.time, "sleep"),
            patch.object(github_api, "info"),
            patch.object(github_api, "warning") as warning,
        ):
            details = github_api.fetch_pr_details_graphql(pr_items, {})

        self.assertEqual([d["additions"] for d in details], [7])
        self.assertEqual(responses, [])
        warning.assert_not_called()

    def test_fetch_pr_details_graphql_falls_back_gracefully_on_404(self):
        pr_items = [
            self._pr_item("acme", "repo", 1),
            self._pr_item("acme", "repo", 2),
        ]

        with (
            patch.object(github_api, "GITHUB_API", "https://api.github.com"),
            patch.object(github_api.requests, "post", return_value=FakeResponse(status_code=404)),
            patch.object(github_api, "info"),
            patch.object(github_api, "warning") as warning,
            patch.object(github_api.time, "sleep") as sleep,
        ):
            details = github_api.fetch_pr_details_graphql(pr_items, {}, batch_size=1)

        self.assertEqual(details, [])
        warning.assert_called_once()
        self.assertIn("404", warning.call_args.args[0])
        # A 404 is permanent: no retries and no further batches.
        sleep.assert_not_called()

    # -- Output wiring --------------------------------------------------

    def test_export_excel_includes_pr_size_and_first_review_columns(self):
        results = [
            self._user_row("alice", median_pr_size=50, median_first_review_hrs=4.5),
            self._user_row("bob", median_pr_size=120, median_first_review_hrs=11.5),
        ]
        run_teams = OrderedDict([("Platform", ["alice", "bob"])])

        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            os.chdir(tmpdir)
            try:
                with patch.object(github_stats, "info"):
                    output_file = github_stats._export_excel(results, run_teams, "company-c")
                workbook = load_workbook(os.path.join(tmpdir, output_file))
            finally:
                os.chdir(original_cwd)

        sheet = workbook["Platform"]
        headers = [
            sheet.cell(row=1, column=col_idx).value
            for col_idx in range(1, len(COLUMNS) + 1)
        ]
        self.assertIn("Median PR Size (lines)", headers)
        self.assertIn("Median 1st Review (hrs)", headers)
        self.assertEqual(
            headers.index("Median PR Size (lines)"),
            headers.index("Median Merge Time (hrs)") + 1,
        )
        self.assertEqual(
            headers.index("Median 1st Review (hrs)"),
            headers.index("Median PR Size (lines)") + 1,
        )

        key_col = {key: col_idx for col_idx, (_, key, _) in enumerate(COLUMNS, 1)}

        def value(row_idx, key):
            return sheet.cell(row=row_idx, column=key_col[key]).value

        def number_format(row_idx, key):
            return sheet.cell(row=row_idx, column=key_col[key]).number_format

        # Declared number formats match the metric semantics.
        self.assertEqual(COLUMN_NUMBER_FORMATS["median_pr_size"], "#,##0")
        self.assertEqual(COLUMN_NUMBER_FORMATS["median_first_review_hrs"], "#,##0.0")
        self.assertEqual(number_format(2, "median_pr_size"), "#,##0")
        self.assertEqual(number_format(2, "median_first_review_hrs"), "#,##0.0")
        self.assertEqual(value(2, "median_pr_size"), 50)
        self.assertEqual(value(2, "median_first_review_hrs"), 4.5)

        rows_by_name = {}
        for row_idx in range(2, sheet.max_row + 1):
            name = sheet.cell(row=row_idx, column=1).value
            if name:
                rows_by_name.setdefault(name, row_idx)

        self.assertIn("TEAM AVERAGE", rows_by_name)
        total_row = rows_by_name["TEAM TOTAL"]
        avg_row = rows_by_name["TEAM AVERAGE"]

        # Both metrics are averages, never sums.
        self.assertIn("median_pr_size", TEAM_AVG_KEYS)
        self.assertIn("median_first_review_hrs", TEAM_AVG_KEYS)
        self.assertNotIn("median_pr_size", TEAM_TOTAL_KEYS)
        self.assertNotIn("median_first_review_hrs", TEAM_TOTAL_KEYS)
        self.assertEqual(value(avg_row, "median_pr_size"), 85.0)
        self.assertEqual(value(avg_row, "median_first_review_hrs"), 8.0)
        self.assertEqual(number_format(avg_row, "median_pr_size"), "#,##0")
        self.assertEqual(number_format(avg_row, "median_first_review_hrs"), "#,##0.0")
        # Blank on TEAM TOTAL (openpyxl round-trips "" as None).
        self.assertIn(value(total_row, "median_pr_size"), ("", None))
        self.assertIn(value(total_row, "median_first_review_hrs"), ("", None))

        expected_ref = f"A1:{get_column_letter(len(COLUMNS))}{len(results) + 1}"
        self.assertEqual(sheet.auto_filter.ref, expected_ref)
        self.assertNotIn("TEAM TOTAL", sheet.auto_filter.ref)
        self.assertNotIn("TEAM AVERAGE", sheet.auto_filter.ref)

    def test_console_tables_show_first_review_and_pr_size(self):
        rows = [self._user_row("alice", median_pr_size=50, median_first_review_hrs=4.5)]
        with patch("output.info") as info:
            print_console_tables(rows)

        lines = [call.args[0] for call in info.call_args_list]
        self.assertTrue(any("1st Review" in line for line in lines), lines)
        self.assertTrue(any("PR Size" in line for line in lines), lines)
        self.assertTrue(any("4.5h" in line for line in lines), lines)
        self.assertTrue(any("50" in line for line in lines), lines)

    def test_print_user_summary_reports_first_review_and_pr_size(self):
        row = self._user_row(
            "alice", median_pr_size=50, median_first_review_hrs=4.5, active_repos=3,
        )
        with patch.object(github_stats, "info") as info:
            github_stats._print_user_summary(row)

        lines = [call.args[0] for call in info.call_args_list]
        self.assertTrue(any("1st review: 4.5h" in line for line in lines), lines)
        self.assertTrue(any("PR size: 50 lines" in line for line in lines), lines)

        # Missing details fall back to N/A instead of breaking the line.
        row["median_pr_size"] = None
        row["median_first_review_hrs"] = None
        with patch.object(github_stats, "info") as info:
            github_stats._print_user_summary(row)
        lines = [call.args[0] for call in info.call_args_list]
        self.assertTrue(any("1st review: N/A" in line for line in lines), lines)
        self.assertTrue(any("PR size: N/A" in line for line in lines), lines)

    def test_collect_user_stats_passes_graphql_details_into_metrics(self):
        pr_details = [
            {"createdAt": "2026-01-01T00:00:00Z", "additions": 20, "deletions": 0},
            {"createdAt": "2026-01-01T00:00:00Z", "additions": 60, "deletions": 0},
        ]
        pr_item = self._pr_item("acme", "repo", 1)

        with (
            patch.object(github_stats, "info"),
            patch.object(
                github_stats, "_collect_api_data",
                return_value=(1, [pr_item], [], [], [], 1, [], 0, 0),
            ),
            patch.object(github_stats, "_process_commits", return_value=([], 0)),
            patch.object(
                github_stats, "fetch_pr_details_graphql", return_value=pr_details,
            ) as fetch_details,
            patch.object(github_stats, "_print_user_summary"),
        ):
            row = github_stats._collect_user_stats(
                "alice", 1, 1, "2026-01-01", "2026-01-31",
                datetime(2026, 1, 1), datetime(2026, 1, 31), 22, {}, "acme",
            )

        fetch_details.assert_called_once()
        self.assertEqual(fetch_details.call_args.args[0], [pr_item])
        self.assertEqual(row["median_pr_size"], 40)
        self.assertIsNone(row["median_first_review_hrs"])

        # No merged PRs: GraphQL is skipped entirely and the columns stay N/A.
        with (
            patch.object(github_stats, "info"),
            patch.object(
                github_stats, "_collect_api_data",
                return_value=(0, [], [], [], [], 0, [], 0, 0),
            ),
            patch.object(github_stats, "_process_commits", return_value=([], 0)),
            patch.object(github_stats, "fetch_pr_details_graphql") as fetch_details,
            patch.object(github_stats, "_print_user_summary"),
        ):
            row = github_stats._collect_user_stats(
                "bob", 1, 1, "2026-01-01", "2026-01-31",
                datetime(2026, 1, 1), datetime(2026, 1, 31), 22, {}, "acme",
            )

        fetch_details.assert_not_called()
        self.assertIsNone(row["median_pr_size"])
        self.assertIsNone(row["median_first_review_hrs"])


if __name__ == "__main__":
    unittest.main()