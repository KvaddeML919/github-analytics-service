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
from metrics import compute_coding_day_stats, compute_weekend_commits
from output import COLUMNS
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


if __name__ == "__main__":
    unittest.main()