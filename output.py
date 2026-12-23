"""Excel and console output formatting."""

from typing import Any, Dict, List, Optional

from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
from logger import info
from openpyxl.utils import get_column_letter

_HEADER_FONT = Font(bold=True, color="FFFFFF", size=11)
_HEADER_FILL = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
_ALT_ROW_FILL = PatternFill(start_color="D9E2F3", end_color="D9E2F3", fill_type="solid")
_THIN_BORDER = Border(
    bottom=Side(style="thin", color="B4C6E7"),
)

COLUMNS = [
    ("Username",                  "username",                  16),
    ("Total PRs",                 "total_prs",                 10),
    ("PRs / Working Day",         "prs_per_working_day",       16),
    ("Merged PRs",                "merged_prs",                11),
    ("Merge Rate %",              "merge_rate_pct",            12),
    ("Avg Merge Time (hrs)",      "avg_merge_time_hrs",        20),
    ("Median Merge Time (hrs)",   "median_merge_time_hrs",     22),
    ("Median PR Size (lines)",    "median_pr_size",            20),
    ("Median 1st Review (hrs)",   "median_first_review_hrs",   22),
    ("Total Commits",             "total_commits",             13),
    ("Commits / Day",             "commits_per_coding_day",    14),
    ("Coding Days / Week",        "avg_coding_days_per_week",  18),
    ("Active Weeks",              "active_weeks",              14),
    ("Weekend Commits",           "weekend_commits",           16),
    ("Active Repos",              "active_repos",              12),
    ("Reviews Given",             "reviews_given",             14),
    ("PRs Commented On",          "prs_commented_on",          17),
]

COLUMN_NUMBER_FORMATS: Dict[str, str] = {
    "total_prs": "#,##0",
    "prs_per_working_day": "0.00",
    "merged_prs": "#,##0",
    "merge_rate_pct": "0.0",
    "avg_merge_time_hrs": "#,##0.0",
    "median_merge_time_hrs": "#,##0.0",
    "median_pr_size": "#,##0",
    "median_first_review_hrs": "#,##0.0",
    "total_commits": "#,##0",
    "commits_per_coding_day": "0.0",
    "avg_coding_days_per_week": "0.0",
    "weekend_commits": "#,##0",
    "active_repos": "#,##0",
    "reviews_given": "#,##0",
    "prs_commented_on": "#,##0",
}

TEAM_AVG_KEYS = [
    "prs_per_working_day",
    "merge_rate_pct",
    "avg_merge_time_hrs",
    "median_merge_time_hrs",
    "median_pr_size",
    "median_first_review_hrs",
    "commits_per_coding_day",
    "avg_coding_days_per_week",
    "weekend_commits",
    "reviews_given",
    "prs_commented_on",
]

# Metrics that make sense to roll up as team sums rather than averages.
TEAM_TOTAL_KEYS = [
    "total_prs",
    "merged_prs",
    "total_commits",
    "weekend_commits",
    "reviews_given",
    "prs_commented_on",
]

_TEAM_AVG_FONT = Font(bold=True, color="FFFFFF", size=11)
_TEAM_AVG_FILL = PatternFill(start_color="2F5496", end_color="2F5496", fill_type="solid")
_TEAM_TOTAL_FONT = Font(bold=True, color="FFFFFF", size=11)
_TEAM_TOTAL_FILL = PatternFill(start_color="1F3864", end_color="1F3864", fill_type="solid")

Row = Dict[str, Any]


def compute_team_averages(rows: List[Row]) -> Dict[str, Any]:
    """Return a dict with team-average values for the keys in TEAM_AVG_KEYS.

    Keys not in TEAM_AVG_KEYS are left blank. None values are excluded from
    the average (so a user with None merge time doesn't drag it down).
    """
    if not rows:
        return {}
    avgs: Dict[str, Any] = {"username": "TEAM AVERAGE"}
    for key in TEAM_AVG_KEYS:
        vals = [r[key] for r in rows if r.get(key) is not None]
        if vals:
            avgs[key] = round(sum(vals) / len(vals), 1)
        else:
            avgs[key] = None
    for _, key, _ in COLUMNS:
        if key not in avgs:
            avgs[key] = ""
    return avgs


def compute_team_totals(rows: List[Row]) -> Dict[str, Any]:
    """Return a dict with team-sum values for the keys in TEAM_TOTAL_KEYS.

    Counts are summed across members. ``merge_rate_pct`` is volume-weighted
    from the summed merged/total PR counts rather than averaged, so one member
    with many PRs cannot be outvoted by a member with a handful. Keys that are
    not totals are left blank.
    """
    if not rows:
        return {}

    totals: Dict[str, Any] = {"username": "TEAM TOTAL"}
    for key in TEAM_TOTAL_KEYS:
        totals[key] = sum(
            r[key] for r in rows
            if isinstance(r.get(key), (int, float)) and not isinstance(r.get(key), bool)
        )

    total_prs = totals.get("total_prs", 0)
    total_merged = totals.get("merged_prs", 0)
    totals["merge_rate_pct"] = (
        min(round(total_merged / total_prs * 100, 1), 100.0) if total_prs else 0.0
    )

    for _, key, _ in COLUMNS:
        if key not in totals:
            totals[key] = ""
    return totals


def _apply_number_format(cell: Any, key: str) -> None:
    """Apply the column's Excel number format to a numeric cell."""
    fmt = COLUMN_NUMBER_FORMATS.get(key)
    if fmt:
        cell.number_format = fmt


def write_stats_sheet(
    ws: Any, rows: List[Row], team_avg: Optional[Row] = None,
    team_total: Optional[Row] = None,
) -> None:
    """Write a formatted stats table into an openpyxl worksheet.

    ``ws`` is an openpyxl Worksheet. ``rows`` is a list of per-user result
    dicts whose keys match the COLUMNS definitions. ``team_avg`` and
    ``team_total`` are optional summary rows appended below a blank separator
    line (totals first, then averages).
    """
    for col_idx, (title, _, width) in enumerate(COLUMNS, 1):
        cell = ws.cell(row=1, column=col_idx, value=title)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    for row_idx, r in enumerate(rows, 2):
        for col_idx, (_, key, _) in enumerate(COLUMNS, 1):
            val = r.get(key)
            if val is None:
                val = ""
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                _apply_number_format(cell, key)

        if row_idx % 2 == 0:
            for col_idx in range(1, len(COLUMNS) + 1):
                ws.cell(row=row_idx, column=col_idx).fill = _ALT_ROW_FILL

        for col_idx in range(1, len(COLUMNS) + 1):
            ws.cell(row=row_idx, column=col_idx).border = _THIN_BORDER

    def _write_summary_row(row_idx: int, values: Row, font: Any, fill: Any) -> None:
        for col_idx, (_, key, _) in enumerate(COLUMNS, 1):
            val = values.get(key)
            if val is None:
                val = ""
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = font
            cell.fill = fill
            cell.border = _THIN_BORDER
            cell.alignment = Alignment(horizontal="center")
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                _apply_number_format(cell, key)

    next_row = len(rows) + 3
    if team_total is not None:
        _write_summary_row(next_row, team_total, _TEAM_TOTAL_FONT, _TEAM_TOTAL_FILL)
        next_row += 1
    if team_avg is not None:
        _write_summary_row(next_row, team_avg, _TEAM_AVG_FONT, _TEAM_AVG_FILL)

    ws.freeze_panes = "B2"
    # AutoFilter covers only the header and user data rows, so the blank
    # separator row and the TEAM TOTAL / TEAM AVERAGE rows stay out of the
    # filter range.
    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{len(rows) + 1}"


def _fmt_val(val: Any, fmt: str = "", prefix: str = "", suffix: str = "", na: str = "N/A") -> str:
    """Format a value for console display, handling None gracefully.

    ``None`` means "cannot be calculated" and renders as ``na``; an empty
    string is a deliberately blank cell (e.g. a column that is not a team
    total) and renders as nothing.
    """
    if val is None:
        return na
    if val == "":
        return ""
    return f"{prefix}{val:{fmt}}{suffix}"


def print_console_tables(
    results: List[Row], team_avg: Optional[Row] = None,
    team_total: Optional[Row] = None,
) -> None:
    """Print the Activity and Collaboration summary tables to stdout."""
    info(f"\n{'─' * 110}")
    info("ACTIVITY")
    hdr1 = (f"{'Username':<20} {'PRs':>6} {'PRs/Day':>8} {'Merged%':>8} "
            f"{'Commits':>8} {'Commits/Day':>12} {'Coding Days':>12} "
            f"{'Active Wks':>11} {'Weekend Commits':>15}")
    info(hdr1)
    info("─" * len(hdr1))

    def _print_activity_row(r: Row) -> None:
        cd_str = _fmt_val(r.get("avg_coding_days_per_week"))
        prs = _fmt_val(r.get("total_prs"), na="")
        commits = _fmt_val(r.get("total_commits"), na="")
        wknd = _fmt_val(r.get("weekend_commits"), na="")
        active_wks = _fmt_val(r.get("active_weeks"), na="")
        info(f"{r.get('username', ''):<20} "
              f"{prs:>6} "
              f"{_fmt_val(r.get('prs_per_working_day')):>8} "
              f"{_fmt_val(r.get('merge_rate_pct'), suffix='%'):>8} "
              f"{commits:>8} "
              f"{_fmt_val(r.get('commits_per_coding_day')):>12} "
              f"{cd_str:>12} "
              f"{active_wks:>11} "
              f"{wknd:>15}")

    for r in results:
        _print_activity_row(r)
    if team_total or team_avg:
        info("─" * len(hdr1))
        if team_total:
            _print_activity_row(team_total)
        if team_avg:
            _print_activity_row(team_avg)

    info(f"\n{'─' * 120}")
    info("COLLABORATION & QUALITY")
    hdr2 = (f"{'Username':<20} {'Reviews':>8} {'Commented':>10} "
            f"{'Merge Time':>11} {'Med Merge':>11} {'1st Review':>11} "
            f"{'PR Size':>8} {'Repos':>6}")
    info(hdr2)
    info("─" * len(hdr2))

    def _print_collab_row(r: Row) -> None:
        merge_str = _fmt_val(r.get("avg_merge_time_hrs"), suffix="h")
        median_str = _fmt_val(r.get("median_merge_time_hrs"), suffix="h")
        first_review_str = _fmt_val(r.get("median_first_review_hrs"), suffix="h")
        pr_size_str = _fmt_val(r.get("median_pr_size"))
        reviews = _fmt_val(r.get("reviews_given"), na="")
        commented = _fmt_val(r.get("prs_commented_on"), na="")
        repos = _fmt_val(r.get("active_repos"), na="")
        info(f"{r.get('username', ''):<20} "
              f"{reviews:>8} "
              f"{commented:>10} "
              f"{merge_str:>11} "
              f"{median_str:>11} "
              f"{first_review_str:>11} "
              f"{pr_size_str:>8} "
              f"{repos:>6}")

    for r in results:
        _print_collab_row(r)
    if team_total or team_avg:
        info("─" * len(hdr2))
        if team_total:
            _print_collab_row(team_total)
        if team_avg:
            _print_collab_row(team_avg)
