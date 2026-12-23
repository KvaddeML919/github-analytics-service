# GitHub Team Stats

Generates a pull request, commit, and code-review report for your GitHub team and exports it to an Excel spreadsheet (`.xlsx`). Works on **macOS** and **Windows**.

---

## Before You Start

Make sure you have:

- **Python 3.9+** — Usually pre-installed on Mac; on Windows download from [python.org](https://www.python.org/downloads/) and check **"Add python.exe to PATH"**.
- **Git** — On Mac run `xcode-select --install` if prompted; on Windows download [Git for Windows](https://git-scm.com/download/win).
- **A GitHub account** with access to your organization's repositories.

---

## Step 1 — Create a GitHub Token (2 minutes)

The tool needs a token to read your team's GitHub activity. Your token is **never saved to disk** — you paste it each time you run a report.

1. Open [github.com/settings/tokens](https://github.com/settings/tokens) and click **Generate new token → Generate new token (classic)**.
2. Check two boxes:
   - **`repo`** *(check the top-level `repo` box)*
   - **`read:org`**
3. Click **Generate token** and copy it somewhere handy (e.g., your password manager).

> **Note:** If your company uses SAML SSO for GitHub, click **Configure SSO** next to your new token and click **Authorize** for your org. If your org blocks Classic tokens, you can use a **Fine-Grained PAT** with read access to org repos/PRs instead.

---

## Step 2 — Install & Set Up Your First Team (3 minutes)

Pick your platform below, open the terminal app, and paste the command:

<details>
<summary><strong>macOS install command</strong></summary>

Open **Terminal** (press `Cmd + Space`, type `Terminal`, press Enter) and paste:

```bash
curl -O https://raw.githubusercontent.com/KvaddeML919/github-analytics-service/main/install.sh && bash install.sh
```

</details>

<details>
<summary><strong>Windows install command</strong></summary>

Open **PowerShell** (Start menu → type `PowerShell`) and paste:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned -Force
irm https://raw.githubusercontent.com/KvaddeML919/github-analytics-service/main/install.ps1 | iex
```

If your company blocks `irm | iex`, run these two lines instead:

```powershell
curl -o install.ps1 https://raw.githubusercontent.com/KvaddeML919/github-analytics-service/main/install.ps1
powershell -ExecutionPolicy Bypass -File install.ps1
```

</details>

The installer will ask you 5 simple questions:

| Prompt | What to type |
|---|---|
| **GitHub organization name** | Just the org name from your GitHub URL — e.g. if your repos are at `github.com/my-company/...`, type `my-company` *(not the full URL)*. |
| **GitHub API base URL** | Just press **Enter** for normal GitHub.com *(only type a URL if your company uses self-hosted GitHub Enterprise)*. |
| **Team name** | Any name you like, e.g. `Payments`. |
| **Username** | Each teammate's **GitHub handle** (e.g. `jsmith` — *not* their email or full name), one per line. Press **Enter on a blank line** when finished with that team, then **Enter again** when finished adding teams. |
| **Add another organization profile?** | Press **Enter** (`N`) unless you track teams across multiple GitHub orgs. |

**Example of what that looks like:**
```text
Enter the GitHub organization name: my-company
GitHub API base URL [https://api.github.com]:          <-- press Enter
  Team name (empty to finish adding teams): Payments
      Username (empty to finish this team): alice
      Username (empty to finish this team): bob
      Username (empty to finish this team):            <-- press Enter (done with Payments)
  Team name (empty to finish adding teams):            <-- press Enter (done with teams)
Add another organization profile? [y/N]:               <-- press Enter
```

When it finishes, you'll have a **GitHub Stats** shortcut right on your Desktop.

---

## Step 3 — Run a Report

1. Double-click **GitHub Stats** on your Desktop (`GitHub Stats.bat` on Windows).
2. Paste your GitHub token *(nothing appears on screen while pasting — that's normal for security; just press Enter)*.
3. Pick a team (or `0` for all teams) and enter how many days back to look *(press Enter for the default `90` days)*.

When it finishes, it prints a summary table and saves an Excel file (`github_stats_<profile>_YYYYMMDD_HHMMSS.xlsx`) inside your install folder:
- **macOS:** `~/github-analytics-service` *(Finder → Go → Go to Folder → `~/github-analytics-service`)*
- **Windows:** `%USERPROFILE%\github-analytics-service`

---

## Adding or Removing Team Members Later

Open `team.txt` inside your install folder using **TextEdit** (Mac) or **Notepad** (Windows), edit the GitHub usernames, and save:

```text
[Payments]
alice
bob

[Platform]
carol
dave
```

Each `[TeamName]` header starts a team (and gets its own tab in Excel). Put one GitHub username per line.

---

## Reference & Advanced Options

<details>
<summary><strong>What Each Metric Means (Metrics Reference)</strong></summary>

The report window is an inclusive range of calendar dates ending yesterday, calculated in **MYT (UTC+8)**. GitHub PR searches use date-only `created` ranges; commit timestamps are converted to MYT and filtered locally using the Git author timestamp (not the push or merge date).

| Report column | What it measures |
|---|---|
| **Total PRs** | PRs authored by the member in the org and created in the window (open, closed, or merged). |
| **PRs / Working Day** | Total PRs divided by Mon–Fri dates in the window (public holidays still count as weekdays). |
| **Merged PRs** | In-window PRs that are merged when the report runs (current status, not merge date). |
| **Merge Rate %** | Merged PRs divided by Total PRs (capped at 100%). |
| **Avg Merge Time (hrs)** | Mean elapsed calendar hours (`merged_at - created_at`) for merged PRs created in the window. `N/A` if none. |
| **Median Merge Time (hrs)** | Median (P50) of the same merge durations — not skewed by one PR left open for weeks. `N/A` if none. |
| **Median PR Size (lines)** | Median (P50) of `additions + deletions` across the member's merged PRs in the window (fetched via batched GraphQL). Not skewed by one giant refactor. `N/A` if unavailable. |
| **Median 1st Review (hrs)** | Median (P50) hours from PR creation to the first human peer review, per merged PR. Bot reviews, self-reviews, and pending reviews are ignored. `N/A` if unavailable. |
| **Total Commits** | Unique non-merge commit SHAs (0 or 1 parent) authored in the window, combining commit search and PR branches (to include squash-merged and open PRs). |
| **Commits / Day** | Total Commits divided by days with at least one commit (commits per *active* day, not calendar day). |
| **Coding Days / Week** | Active commit dates normalized to a 7-day week (Appfire Flow formula: weekends count, zero-commit weeks are omitted, partial weeks are normalized). `N/A` if none. |
| **Active Weeks** | ISO calendar weeks with at least one non-merge commit out of all ISO weeks touched by the window, shown as `active/total` (e.g., `12/13`). |
| **Weekend Commits** | Unique non-merge commits authored on Saturday or Sunday (MYT) within the window. |
| **Active Repos** | Distinct repositories represented in the member's collected commit records (includes merge commits). |
| **Reviews Given** | In-window PRs on which GitHub identifies the member as a reviewer (counts PRs, not individual review rounds). |
| **PRs Commented On** | Other authors' in-window PRs on which the member commented (counts PRs, not comment count). |

- **TEAM TOTAL row:** Sums **Total PRs**, **Merged PRs**, **Total Commits**, **Weekend Commits**, **Reviews Given**, and **PRs Commented On** across the team. Its **Merge Rate %** is *volume-weighted* (`total merged / total PRs`). Non-additive columns are left blank.
- **TEAM AVERAGE row:** Arithmetic mean of each member's displayed metric (`N/A` values omitted).
- **GitHub API limits:** GitHub Search caps any single query at 1,000 items, and any single PR's commits endpoint at 250 commits. For date-bounded searches (merged/unmerged PRs and commits), the tool automatically splits the date range whenever a query exceeds 1,000 results so 365-day runs don't silently truncate. Warnings are printed if a single day exceeds 1,000 results, if a PR hits the 250-commit cap, or if a PR request fails after retries.

</details>

<details>
<summary><strong>How to Interpret the Data (Reading the Report)</strong></summary>

Think of this report as a **team health diagnostic**, not an individual scorecard. Most numbers only tell a real story when read *together*.

### 1. PR Flow & Speed — *How smoothly does work ship?*

```text
PR Opened ───[ Median 1st Review ]───► 1st Human Review ───[ Review & Rework ]───► Merged
          ◄────────────────────────── Median Merge Time ──────────────────────────►
```

- **Total PRs, PRs / Working Day, Merged PRs, Merge Rate %**
  - Shows shipping volume and completion rate.
  - A healthy **Merge Rate %** is typically **80–95%** over 90–365 days. Note that PRs opened in the last few days of the window haven't had time to merge yet, so shorter windows (e.g., 14 days) naturally look slightly lower.
  - **Low Merge Rate % (<70%)** over a long window can mean abandoned experiments, unclear requirements, or PRs sitting open indefinitely.
- **Avg Merge Time vs. Median Merge Time (hrs)**
  - **Median (P50)** is the typical PR (half merged faster, half slower). **Avg (mean)** gets dragged up by outliers.
  - *Example:* 9 PRs merged in 4h + 1 stale PR open for 500h → **Median = 4.5h**, **Avg = 53.8h**.
  - **Low Median + High Avg:** Day-to-day flow is healthy, just a handful of stale or early Draft PRs sitting open for weeks.
  - **High Median + High Avg:** *Most* PRs are slow — look at **Median 1st Review** and **Median PR Size** to see why.
- **Median 1st Review (hrs) — *Pickup Time***
  - Measures how long a PR waits before a human teammate reviews it (bots, self-reviews, and pending drafts are ignored).
  - **High 1st Review + High Merge Time:** PRs are sitting untouched in the review queue → check reviewer overload, Slack alerts, or PR assignment habits.
  - **Low 1st Review (e.g., 2h) + High Merge Time (e.g., 48h):** Teammates respond quickly, so the delay happens *after* first review → check PR size, heavy back-and-forth rework, or slow/flaky CI.
- **Median PR Size (lines)**
  - Median `additions + deletions` across merged PRs. Smaller PRs (e.g., **<200–400 lines**) get reviewed faster and carry lower bug risk.
  - **Large Median PR Size + Slow 1st Review / Merge Time:** Reviewers are avoiding huge diffs — breaking work into smaller PRs is usually the fastest lever to speed up a team.

### 2. Coding Rhythm & Workload — *Is the pace steady and sustainable?*

- **Total Commits & Commits / Day**
  - Directional activity indicator only — **do not treat commit count as a productivity ranking**. Two equally strong engineers can differ by 5× purely from Git habits (committing every small save vs. squashing locally). Also note that squash- and rebase-merged PRs can slightly inflate commit counts because branch SHAs and main-branch SHAs differ.
- **Coding Days / Week & Active Weeks**
  - **Coding Days / Week** follows Appfire Flow's formula (zero-commit weeks are excluded so PTO doesn't distort normal working rhythm). Around **3.5–4.5** is typical for hands-on engineers (lower is normal for tech leads/managers spending time on design, reviews, and planning).
  - Always read it next to **Active Weeks** (e.g., `48/52` vs. `4/52`) — `4.0 coding days/week` across `4/52` weeks means someone only committed during 4 weeks of the year (onboarding, leave, or mostly non-coding work).
- **Weekend Commits**
  - A **burnout / sustainability signal**, not a badge of honor. Occasional weekend commits happen around releases, but sustained high weekend commits across a team can point to unrealistic deadlines, on-call toil, or after-hours crunch.
- **Active Repos**
  - Measures **breadth / context-switching**. High Active Repos is normal for platform/infra/staff engineers; for a product engineer, touching 20+ repos alongside slow merge times can signal excessive context-switching.

### 3. Collaboration — *Who is unblocking the team?*

- **Reviews Given & PRs Commented On**
  - Highlights **team multipliers** — senior engineers and tech leads often have fewer authored PRs but very high Reviews Given because they spend their time unblocking everyone else.
  - **Healthy balance:** Compare Reviews Given to Total PRs across the team. If 1–2 people are doing 60%+ of all reviews, you have a **bus-factor / review bottleneck** (and those people are usually why **Median 1st Review** spikes when they go on PTO).
  - *Caveat:* On short lookbacks (14–30 days), reviews on PRs created before the window aren't included; on 90–365 day runs this effect is minor.

### 4. Reading `TEAM TOTAL` vs. `TEAM AVERAGE`

- **`TEAM TOTAL`** gives the real team-wide scale (summed PRs, commits, reviews, weekend commits) and the **volume-weighted Merge Rate %** (`total merged ÷ total PRs`). Use this when reporting team output or overall merge rate.
- **`TEAM AVERAGE`** is the unweighted mean per member (`N/A` omitted). Useful for seeing a typical individual's numbers, though a member with 2 PRs counts equally with a member with 200 PRs.

### 5. Guardrails (What *Not* to Do)

- **Never judge an engineer from one column.** Low PR count + high Reviews Given often describes your strongest tech lead.
- **Watch for Draft PRs & unlinked Git emails.** Opening early Draft PRs increases elapsed Merge Time even though it's a good engineering habit; committing with a local Git email not linked to GitHub causes commit metrics to undercount.
- **Use numbers to ask questions, not set quotas.** Good question: *"Our Median 1st Review jumped to 28h — are PRs too big or do we need a review rotation?"* Bad target: *"Everyone must hit 10 commits/day."*

</details>

<details>
<summary><strong>Advanced: Multiple Organizations, GitHub Enterprise &amp; CLI Usage</strong></summary>

### Multiple Organization Profiles
- Your first org uses root-level `org.txt`, `team.txt` (and optional `api.txt`) as the `default` profile.
- Additional orgs live under `profiles/<profile-name>/` containing `org.txt`, `team.txt`, and (for GitHub Enterprise only) `api.txt`.
- You can add profiles either by re-running the installer and answering `y` to *"Add another organization profile?"*, or by creating the folder manually:

```bash
mkdir -p ~/github-analytics-service/profiles/company-b
printf 'company-b\n' > ~/github-analytics-service/profiles/company-b/org.txt
```

### GitHub Enterprise Server (GHES)
- Put the **API base URL** — *not* the org web page URL — in `api.txt` (or enter it when the installer prompts for `GitHub API base URL`).
- Example: if your org page is `https://github.example.com/tc`, enter:
  - **Organization name:** `tc`
  - **GitHub API base URL:** `https://github.example.com/api/v3`

### Running from the Command Line & Environment Variables
Tokens are never saved, but you can pass one via environment variable `GITHUB_TOKEN_<PROFILE>` (profile name uppercased, punctuation replaced with `_`; legacy `GITHUB_TOKEN` works for `default`):

```bash
export GITHUB_TOKEN_COMPANY_B='your-token'
cd ~/github-analytics-service
python3 github_stats.py --profile company-b 90
```

Omit `--profile` to pick interactively.

</details>

<details>
<summary><strong>Troubleshooting</strong></summary>

| Problem | What to check |
|---|---|
| **Cannot access organization (HTTP 403)** | Read the `GitHub says:` line printed by the tool. Common causes: org SAML SSO not authorized, Classic PATs disabled by org policy (try a Fine-Grained PAT), IP allow list (connect to corporate VPN), or exhausted rate limit. |
| **Token missing scopes** | Ensure your Classic PAT has top-level `repo` plus `read:org` (or `write:org`/`admin:org`). |
| **Organization not found (404)** | Check `org.txt` (or `profiles/<name>/org.txt`) — it must contain only the org slug (e.g. `my-company`), not a full URL. |
| **All results are zero** | Double-check GitHub usernames (handles, not emails), the selected profile/org, and repo access. |
| **Missing `requests` or `openpyxl`** | Open Terminal/PowerShell, `cd` to the install folder, and run `python3 -m pip install -r requirements.txt` (or `python -m pip install -r requirements.txt` on Windows). |
| **Rate limit or slow 365-day run** | The tool automatically backs off and retries rate limits and connection resets; for large teams over 365 days, allow extra time or run one team at a time. |

</details>
