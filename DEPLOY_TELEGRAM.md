# Free live scan → Telegram (step by step)

This runs the watcher **for free, in the cloud, forever**, and pings your phone
with new Trust & Safety roles as **company + link**. No server, no credit card,
no cost. It uses **GitHub Actions** (free compute) + **Telegram** (free
notifications). The watcher only reads job boards — it never applies for you.

> Why Telegram? It's free, instant, works on phone + desktop, and its bot API is
> trivial to script. (Slack, Discord, and the free push service **ntfy.sh** also
> work — see the bottom — but Telegram is the simplest "better than email".)

---

## Part A — Create your Telegram bot (5 minutes, free)

1. In Telegram, open a chat with **@BotFather**.
2. Send `/newbot`. Pick a name and a username ending in `bot`.
3. BotFather replies with a **bot token** like `8123456789:AAH....`. Copy it.
4. Open a chat with **your new bot** and send it any message (e.g. `hi`) — this
   lets the bot message you back.
5. Get your **chat id**: open this URL in a browser (paste your token in):
   `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates`
   Find `"chat":{"id":123456789,...}` — that number is your **chat id**.

You now have two values: **TELEGRAM_BOT_TOKEN** and **TELEGRAM_CHAT_ID**.

---

## Part B — Add them to GitHub (2 minutes)

1. Go to your repo on GitHub → **Settings** → **Secrets and variables** →
   **Actions** → **New repository secret**.
2. Add two secrets:
   - `TELEGRAM_BOT_TOKEN` = the bot token from step A3
   - `TELEGRAM_CHAT_ID` = the chat id from step A5

That's it — the workflow at `.github/workflows/job-watcher.yml` is already in the
repo. It runs **hourly** and on demand.

---

## Part C — Turn it on & test (1 minute)

1. Repo → **Actions** tab → enable workflows if prompted.
2. Pick **"T&S job watcher"** → **Run workflow** (manual trigger) to test now.
3. Watch the run; within ~1–2 min you should get a Telegram message listing new
   Trust & Safety roles (company + link). After that it fires every hour
   automatically.

To send a one-off test ping without a full scan, the workflow step
`python3 job_watcher.py --test-notify` (run locally with the env vars set) also
confirms delivery.

---

## Is it really free?

Yes.
- **Telegram Bot API** — free, unlimited.
- **GitHub Actions** — free tier is **2,000 minutes/month** for private repos.
  Hourly runs cost ~1–2 min each ≈ **720–1,440 min/month → within free**.
  Making the repo **public** gives **unlimited** Actions minutes (also free).
- **The Muse** job API and all the ATS APIs (Greenhouse/Lever/Ashby/Workday/
  Workable) — free, no key.

Two free-tier notes:
- GitHub **pauses scheduled workflows after 60 days of no repo activity** — just
  push a commit (or click *Run workflow*) to keep it alive.
- Scheduled runs can be **delayed a few minutes** under GitHub load; fine for a
  job hunt.

---

## Tuning

- **Cadence**: edit the `cron:` line in `.github/workflows/job-watcher.yml`
  (`"17 * * * *"` = hourly). Use `"17 */3 * * *"` for every 3 hours, etc.
- **Locations**: edit `JOB_LOCATIONS` in the workflow `env:`.
- **Add companies**: confirmed ATS slugs go in `CANDIDATE_WATCHLIST` /
  `CANDIDATE_WORKDAY` / `CANDIDATE_CUSTOM` in `job_watcher.py`; `--init` verifies
  and promotes the live ones automatically each run.

## Alternatives to Telegram (all free)

- **ntfy.sh** — zero-signup push: subscribe to a topic in the ntfy app, then set
  `SLACK_WEBHOOK_URL` style isn't used; instead you'd add a tiny ntfy POST. Ask
  and I'll wire a `fetch`-based ntfy notifier.
- **Slack** — create an Incoming Webhook, set `SLACK_WEBHOOK_URL` secret.
- **Discord** — a channel webhook works with the Slack-compatible payload.
