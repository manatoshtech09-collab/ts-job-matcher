# ts-job-matcher — Trust & Safety Role Signal Classifier & ATS Watcher

> **Status: Archived Reference Showcase** — Maintained cleanly as a portfolio example of zero-dependency Python rule classification, SQLite state persistence, and read-only ATS feed integration. Scheduled automation is intentionally disabled; `--self-test` demonstrates the full pipeline offline.

A zero-dependency Python 3 tool that classifies Trust & Safety, Platform Integrity, Fraud, and Risk Operations postings using layered deterministic regex rules (`Exclude → Standalone → Domain + Level`), maintains idempotent SQLite state, validates links via HTTP, and formats alerts.

## Matching Logic

Each posting is evaluated in deterministic order:

1. **Exclude** — drops early-career, generic software engineering, sales/marketing, recruiting, customer support, and frontline moderator titles (`EXCLUDE_PATTERNS`).
2. **Standalone** — high-confidence full role match such as *Trust & Safety Operations Manager* (`STANDALONE_PATTERNS`).
3. **Domain + Level** — requires both a domain signal (`DOMAIN_PATTERNS`: fraud, integrity, trust, safety, risk, abuse) and a leadership/seniority signal (`LEVEL_PATTERNS`: manager, lead, head, director).
4. **Otherwise** — rejected with an explicit diagnostic reason.

## Quick Start (Offline Demo — No Keys Needed)

Requires Python 3.10+ (standard library only, zero `pip install` dependencies).

```bash
git clone https://github.com/manatoshtech09-collab/ts-job-matcher.git
cd ts-job-matcher

# Run the offline end-to-end self-test (SQLite dedupe, filtering, ranking, formatting)
python3 job_watcher.py --self-test

# Match sample titles from CLI or file
python3 job_matcher.py
python3 job_matcher.py --file jobs.txt --matches-only
```

## Library Usage

```python
from job_matcher import scan_jobs, match_job

for result in scan_jobs(["Fraud Operations Manager", "Sales Lead"]):
    print(result.title, result.matched, result.reason)

single = match_job("Head of Platform Integrity")
assert single.matched
```

## Watcher Architecture (`job_watcher.py`)

```text
fetch (Greenhouse / Lever / Ashby / Workday / Workable)
  -> normalize -> role classification (job_matcher) -> location filter
  -> score / rank -> SQLite upsert -> live URL check -> dry-run / webhook notify
```

> **Read-only by design:** Never logs into portals, fills forms, or submits applications. When notification secrets are unset, alerts print cleanly in dry-run mode.

## Configuration & Deployment Reference

See [`.env.example`](.env.example), [`DEPLOY_TELEGRAM.md`](DEPLOY_TELEGRAM.md), and systemd templates under [`deploy/`](deploy) for optional self-hosted execution.

## Author

**Manatosh Maiti** — Trust & Safety & Platform Integrity Leader ([Portfolio](https://manatoshtech09-collab.github.io/) · [LinkedIn](https://linkedin.com/in/manatoshmaiti))
