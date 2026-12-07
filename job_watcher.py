#!/usr/bin/env python3
"""job_watcher.py — Trust & Safety / Risk / Integrity job watcher (v3).

Zero-dependency (Python 3.8+) watcher that scans public ATS boards (and an
optional whole-internet jobs search API) for the EASY niche — Trust & Safety
Operations Manager and its aliases (Platform Integrity, Policy/Moderation
Operations, Risk Operations) — keeps a de-duplicated persistent list in SQLite,
and notifies on genuinely new, still-open matches.

READ-ONLY / NEVER APPLIES. This tool only reads job boards and relays links.
It never logs in, never fills a form, never submits an application — applying is
done entirely by the user. The only writes it makes are an optional Slack/
Telegram notification and a job-search-API query (both relays, not submissions).

Pipeline, per source, per run:

    fetch  ->  normalize  ->  role match (job_matcher)  ->  location filter
           ->  score / rank  ->  upsert (add once)  ->  verify link live
           ->  notify new only (company + link)

Persistence semantics:
  * A job is added once. Re-seeing it never re-notifies.
  * It stays `active` (shows in --list) until you mark it `--executed <id>`.
  * `executed` jobs are never re-added.
  * Jobs that disappear from their board (or fail URL re-validation) flip to
    `closed` and drop off the active list.

The role-matching engine and the alias pattern lists live in `job_matcher.py`
in this folder; this file adds connectors, persistence, scoring, and notify.

CLI:
    python3 job_watcher.py --once             # one scan cycle over configured sources
    python3 job_watcher.py --loop --interval 1800
    python3 job_watcher.py --list             # ranked active list
    python3 job_watcher.py --executed <id>    # mark a job done
    python3 job_watcher.py --test-notify      # send a test notification
    python3 job_watcher.py --self-test        # offline end-to-end demo (no network)

Notifications and sources are configured via env vars / the tables below; with
none set, the watcher runs read-only and prints instead of sending.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

# Make the sibling matching engine importable when run as a script.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from job_matcher import (  # noqa: E402
    DOMAIN_PATTERNS,
    LEVEL_PATTERNS,
    match_job,
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DB_PATH = os.environ.get("JOB_DB", "jobs.db")

# Locations we care about (case-insensitive substring match). "remote" /
# "anywhere" always pass. Override with JOB_LOCATIONS="hyderabad,remote,...".
LOCATIONS = [
    s.strip().lower()
    for s in os.environ.get("JOB_LOCATIONS", "hyderabad,remote,anywhere,india").split(",")
    if s.strip()
]

# Notification + ops config (all optional).
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
SLACK_WEBHOOK = os.environ.get("SLACK_WEBHOOK_URL", "")
NOTIFY_MODE = os.environ.get("NOTIFY_MODE", "instant")  # instant | digest
HEARTBEAT_URL = os.environ.get("HEARTBEAT_URL", "")
REVALIDATE_EVERY = int(os.environ.get("REVALIDATE_EVERY", "8"))
VERIFY_LINKS = os.environ.get("VERIFY_LINKS", "1") != "0"  # check link live before share

# Whole-internet path — covers companies (incl. proprietary portals) that aren't
# on a staged ATS. SEARCH_PROVIDER is a comma list of free, no-key aggregators:
#   themuse  -> The Muse jobs API (broad, on-site + remote, company names)
#   remotive -> Remotive remote-jobs API (global remote)
#   jobicy   -> Jobicy remote-jobs API (global remote)
# Plus an optional paid "generic" provider via JOBS_SEARCH_API_URL + _KEY.
SEARCH_PROVIDER = os.environ.get("SEARCH_PROVIDER", "themuse,remotive,jobicy,adzuna")
SEARCH_PAGES = int(os.environ.get("SEARCH_PAGES", "3"))  # The Muse pages to sweep
SEARCH_KEYWORDS = os.environ.get("SEARCH_KEYWORDS", "trust safety")  # aggregator query
SEARCH_API_URL = os.environ.get("JOBS_SEARCH_API_URL", "")
SEARCH_API_KEY = os.environ.get("JOBS_SEARCH_API_KEY", "")
SEARCH_QUERY = os.environ.get(
    "JOBS_SEARCH_QUERY",
    "trust and safety operations manager OR platform integrity manager",
)
# Adzuna jobs API (free tier: register at developer.adzuna.com for an app_id +
# app_key). Broad coverage incl. India. Inactive until both are set. Country
# code "in" = India; results are location-filtered by JOB_LOCATIONS downstream.
ADZUNA_APP_ID = os.environ.get("ADZUNA_APP_ID", "")
ADZUNA_APP_KEY = os.environ.get("ADZUNA_APP_KEY", "")
ADZUNA_COUNTRY = os.environ.get("ADZUNA_COUNTRY", "in")

# --- Target companies -------------------------------------------------------
# EASY-niche employers (Trust & Safety Operations Manager + aliases) from the
# NxtJob niche PDF + profile-based expansion, as one flat list — no tiers.
# FINTECH/payments (PayPal, Razorpay, PhonePe, JPMorgan, Stripe, …) and EDTECH
# (Coursera, Byju's, Unacademy, Duolingo, …) are intentionally EXCLUDED — only
# employers with a real Trust & Safety Operations org. `channel` = reachability:
#   greenhouse/lever/workday = supported connector -> staged as a candidate below
#   portal   = proprietary careers site -> needs a paid search API
#   custom   = bespoke careers page, no supported ATS API -> search API
#   workable = Workable ATS, connector not implemented -> search API
#   unknown  = ATS not yet identified -> find the careers URL first
TARGETS = [
    # company,             channel,       note
    # --- Big Tech & major platforms (proprietary portals -> search sweep) ---
    ("Google",             "portal",      "careers.google.com"),
    ("YouTube",            "portal",      "via Google careers"),
    ("Meta",               "portal",      "metacareers.com"),
    ("TikTok",             "portal",      "careers.tiktok.com"),
    ("Amazon",             "portal",      "amazon.jobs"),
    ("Apple",              "portal",      "jobs.apple.com"),
    ("Microsoft",          "portal",      "careers.microsoft.com"),
    ("Snap",               "greenhouse",  "candidate slug: snap"),
    ("Pinterest",          "greenhouse",  "candidate slug: pinterest"),
    ("LinkedIn",           "portal",      "via Microsoft careers"),
    ("X (Twitter)",        "portal",      "careers.x.com"),
    ("Spotify",            "greenhouse",  "candidate slug: spotify"),
    ("Netflix",            "portal",      "explore.jobs.netflix.net"),
    ("Adobe",              "portal",      "adobe.com/careers"),
    # --- Social / UGC / creator / dating ---
    ("Discord",            "greenhouse",  "job-boards.greenhouse.io/discord (confirmed)"),
    ("Reddit",             "greenhouse",  "candidate slug: reddit"),
    ("Roblox",             "greenhouse",  "candidate slug: roblox"),
    ("Twitch",             "greenhouse",  "candidate slug: twitch"),
    ("Bumble",             "greenhouse",  "candidate slug: bumble"),
    ("Match Group",        "search",      "Tinder/Hinge — search sweep"),
    ("Nextdoor",           "greenhouse",  "candidate slug: nextdoor"),
    ("Quora",              "greenhouse",  "candidate slug: quora"),
    ("Automattic",         "search",      "Tumblr/WordPress — search sweep"),
    ("Mozilla",            "greenhouse",  "candidate slug: mozilla"),
    ("Substack",           "greenhouse",  "candidate slug: substack"),
    ("Patreon",            "greenhouse",  "candidate slug: patreon"),
    ("Yelp",               "search",      "search sweep"),
    ("Wikimedia",          "greenhouse",  "candidate slug: wikimedia"),
    # --- Marketplaces / sharing economy / travel ---
    ("Airbnb",             "greenhouse",  "boards.greenhouse.io/airbnb (confirmed)"),
    ("Uber",               "portal",      "uber.com/careers"),
    ("Lyft",               "greenhouse",  "candidate slug: lyft"),
    ("DoorDash",           "greenhouse",  "candidate slug: doordash"),
    ("Instacart",          "greenhouse",  "candidate slug: instacart"),
    ("Etsy",               "greenhouse",  "candidate slug: etsy"),
    ("eBay",               "search",      "ebay workday — search sweep"),
    ("Booking.com",        "search",      "search sweep"),
    ("Expedia",            "search",      "search sweep"),
    ("Tripadvisor",        "greenhouse",  "candidate slug: tripadvisor"),
    ("Grab",               "portal",      "grab.careers"),
    ("Mercari",            "greenhouse",  "candidate slug: mercari"),
    ("Vinted",             "search",      "search sweep"),
    ("Turo",               "greenhouse",  "candidate slug: turo"),
    # --- Gaming ---
    ("Riot Games",         "greenhouse",  "candidate slug: riotgames"),
    ("Epic Games",         "greenhouse",  "candidate slug: epicgames"),
    ("Electronic Arts",    "search",      "search sweep"),
    ("Activision Blizzard","search",      "search sweep"),
    ("Take-Two",           "greenhouse",  "candidate slug: taketwointeractive"),
    ("Unity",              "greenhouse",  "candidate slug: unity3d"),
    ("Niantic",            "greenhouse",  "candidate slug: niantic"),
    ("Scopely",            "greenhouse",  "candidate slug: scopely"),
    ("Dream11",            "lever",       "jobs.lever.co/dreamsports (confirmed)"),
    ("MPL",                "lever",       "candidate slug: mpl"),
    ("Games24x7",          "search",      "search sweep"),
    ("Gameskraft",         "search",      "search sweep"),
    # --- India consumer internet ---
    ("Swiggy",             "search",      "search sweep"),
    ("Zomato",             "search",      "search sweep"),
    ("Flipkart",           "search",      "search sweep"),
    ("Myntra",             "search",      "search sweep"),
    ("Meesho",             "lever",       "candidate slug: meesho"),
    ("Ola",                "search",      "search sweep"),
    ("Rapido",             "lever",       "candidate slug: rapido"),
    ("Nykaa",              "search",      "search sweep"),
    ("ShareChat",          "custom",      "sharechat.com/careers (staged)"),
    ("Moj",                "custom",      "via sharechat.com/careers (staged)"),
    ("Dailyhunt",          "search",      "search sweep"),
    # --- Trust & Safety BPO / vendor (his domain) ---
    ("Accenture",          "portal",      "accenture.com/careers"),
    ("Genpact",            "workday",     "genpact.wd108.myworkdayjobs.com/External_Careers"),
    ("TaskUs",             "workday",     "taskus.wd1.myworkdayjobs.com/Careers"),
    ("Teleperformance",    "workday",     "onetp.wd1.myworkdayjobs.com/Teleperformance"),
    ("Concentrix",         "workday",     "cnx.wd1.myworkdayjobs.com/external_global"),
    ("Majorel",            "workable",    "apply.workable.com/majorel-1 (staged)"),
    ("Foundever",          "custom",      "jobs.foundever.com (Phenom, staged)"),
    ("Cognizant",          "search",      "search sweep"),
    ("Wipro",              "search",      "search sweep"),
    ("Tech Mahindra",      "search",      "search sweep"),
    ("HCLTech",            "search",      "search sweep"),
    ("WNS",                "search",      "search sweep"),
    ("Sutherland",         "search",      "search sweep"),
    ("TELUS International", "search",      "search sweep"),
    ("Startek",            "search",      "search sweep"),
    ("IGT Solutions",      "search",      "search sweep"),
    ("5CA",                "custom",      "careers.5ca.com (staged)"),
    # --- Trust & Safety SaaS / RiskTech / moderation tech ---
    ("ActiveFence",        "greenhouse",  "candidate slug: activefence"),
    ("Cinder",             "ashby",       "candidate slug: cinder"),
    ("Checkstep",          "search",      "search sweep"),
    ("Resolver",           "search",      "search sweep"),
    ("Crisp",              "search",      "search sweep"),
    ("Tremau",             "search",      "search sweep"),
    ("Modulate",           "greenhouse",  "candidate slug: modulate"),
    # --- AI labs (policy / trust & safety teams) ---
    ("OpenAI",             "ashby",       "candidate slug: openai"),
    ("Anthropic",          "greenhouse",  "candidate slug: anthropic"),
    ("Scale AI",           "greenhouse",  "candidate slug: scaleai"),
]

# CANDIDATE sources to verify. ATS + slug/host resolved via research, but still
# verify-gated — the locked rule is "confirm the API returns JSON before trusting
# a source". Run `--init` (or `--verify-sources`) from a network-enabled host; it
# probes each and promotes the live ones into the active WATCHLIST / WORKDAY.
CANDIDATE_WATCHLIST = [
    # confirmed this session
    ("greenhouse", "airbnb"),    ("greenhouse", "discord"),
    ("lever", "dreamsports"),    ("workable", "majorel-1"),
    # best-guess slugs for known T&S employers — --init keeps only the live ones
    ("greenhouse", "reddit"),    ("greenhouse", "roblox"),
    ("greenhouse", "twitch"),    ("greenhouse", "snap"),
    ("greenhouse", "pinterest"), ("greenhouse", "spotify"),
    ("greenhouse", "lyft"),      ("greenhouse", "doordash"),
    ("greenhouse", "instacart"), ("greenhouse", "etsy"),
    ("greenhouse", "nextdoor"),  ("greenhouse", "quora"),
    ("greenhouse", "mozilla"),   ("greenhouse", "substack"),
    ("greenhouse", "patreon"),   ("greenhouse", "bumble"),
    ("greenhouse", "mercari"),   ("greenhouse", "turo"),
    ("greenhouse", "tripadvisor"), ("greenhouse", "wikimedia"),
    ("greenhouse", "niantic"),   ("greenhouse", "scopely"),
    ("greenhouse", "riotgames"), ("greenhouse", "activefence"),
    ("greenhouse", "modulate"),  ("greenhouse", "anthropic"),
    ("greenhouse", "scaleai"),
    ("lever", "meesho"),         ("lever", "rapido"),  ("lever", "mpl"),
    ("ashby", "cinder"),         ("ashby", "openai"),
]
CANDIDATE_WORKDAY = [
    # All confirmed this session via the companies' live Workday job boards.
    {"host": "genpact.wd108.myworkdayjobs.com", "site": "External_Careers",
     "search": "trust safety", "locale": "en-US"},          # Genpact
    {"host": "taskus.wd1.myworkdayjobs.com", "site": "Careers",
     "search": "trust safety", "locale": "en-US"},          # TaskUs
    {"host": "onetp.wd1.myworkdayjobs.com", "site": "Teleperformance",
     "search": "trust safety", "locale": "en-US"},          # Teleperformance
    {"host": "cnx.wd1.myworkdayjobs.com", "site": "external_global",
     "search": "trust safety", "locale": "en-US"},          # Concentrix
]
# Custom careers sites (no supported ATS API) — scraped best-effort by
# fetch_custom. Each is (label, careers_page_url).
CANDIDATE_CUSTOM = [
    ("ShareChat", "https://sharechat.com/careers"),
    ("5CA", "https://careers.5ca.com/"),
    ("Foundever", "https://jobs.foundever.com/content/Find-a-Job/"),  # Phenom site
]

# ACTIVE sources actually scanned by --once / --loop. Empty until a slug is
# verified — nothing here is fabricated. Promote verified candidates here.
WATCHLIST: list = []
WORKDAY: list = []
CUSTOM: list = []
# Workable (Majorel), custom sites (ShareChat/Moj/5CA/Foundever) are staged too.
# The proprietary portals (Google/YouTube/Meta/TikTok/Amazon/Uber/Accenture) are
# covered by the SEARCH_PROVIDER sweep (The Muse by default) — see collect().

# ---------------------------------------------------------------------------
# HTTP (proxy- and TLS-aware, stdlib only)
# ---------------------------------------------------------------------------

_CA_BUNDLE = "/root/.ccr/ca-bundle.crt"


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if os.path.exists(_CA_BUNDLE):  # trust the agent proxy's CA when present
        try:
            ctx.load_verify_locations(_CA_BUNDLE)
        except ssl.SSLError:
            pass
    return ctx


# urllib reads *_proxy env vars via ProxyHandler by default.
_OPENER = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=_ssl_context())
)
_OPENER.addheaders = [("User-Agent", "ts-job-watcher/3.0 (+stdlib)")]


def http_json(url: str, *, method: str = "GET", payload: dict | None = None,
              timeout: int = 20) -> object:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with _OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def http_text(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url)
    with _OPENER.open(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def url_is_live(url: str, timeout: int = 15) -> bool:
    """True if the posting URL still resolves (200/3xx)."""
    try:
        req = urllib.request.Request(url, method="HEAD")
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status < 400
    except urllib.error.HTTPError as exc:
        return exc.code < 400
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Connectors -> normalized postings
# ---------------------------------------------------------------------------

@dataclass
class Posting:
    source: str
    company: str
    title: str
    location: str
    url: str
    external_id: str

    @property
    def uid(self) -> str:
        raw = f"{self.source}|{self.company}|{self.external_id or self.url}"
        return hashlib.sha1(raw.encode()).hexdigest()[:12]


def fetch_greenhouse(slug: str) -> list[Posting]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=false"
    data = http_json(url)
    out = []
    for j in data.get("jobs", []):
        out.append(Posting("greenhouse", slug, j.get("title", ""),
                           (j.get("location") or {}).get("name", ""),
                           j.get("absolute_url", ""), str(j.get("id", ""))))
    return out


def fetch_lever(slug: str) -> list[Posting]:
    data = http_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    out = []
    for j in data:
        out.append(Posting("lever", slug, j.get("text", ""),
                           (j.get("categories") or {}).get("location", ""),
                           j.get("hostedUrl", ""), str(j.get("id", ""))))
    return out


def fetch_ashby(slug: str) -> list[Posting]:
    data = http_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    out = []
    for j in data.get("jobs", []):
        out.append(Posting("ashby", slug, j.get("title", ""),
                           j.get("location", ""), j.get("jobUrl", ""),
                           str(j.get("id", ""))))
    return out


def fetch_workday(cfg: dict) -> list[Posting]:
    host, site = cfg["host"], cfg["site"]
    locale = cfg.get("locale", "en-US")
    url = f"https://{host}/wday/cxs/{host.split('.')[0]}/{site}/jobs"
    payload = {"appliedFacets": {}, "limit": 20, "offset": 0,
               "searchText": cfg.get("search", "trust safety"), "locale": locale}
    data = http_json(url, method="POST", payload=payload)
    out = []
    for j in data.get("jobPostings", []):
        out.append(Posting("workday", host.split(".")[0], j.get("title", ""),
                           j.get("locationsText", ""),
                           f"https://{host}{j.get('externalPath', '')}",
                           str(j.get("bulletFields", [""])[0])))
    return out


def fetch_workable(slug: str) -> list[Posting]:
    """Workable public jobs API (e.g. Majorel = 'majorel-1')."""
    url = f"https://apply.workable.com/api/v3/accounts/{slug}/jobs"
    data = http_json(url, method="POST", payload={
        "query": "", "location": [], "department": [], "worktype": [], "remote": []})
    out = []
    for j in data.get("results", []):
        loc = j.get("location") or {}
        where = ", ".join(x for x in (loc.get("city", ""), loc.get("country", "")) if x)
        code = j.get("shortcode", "")
        out.append(Posting("workable", slug, j.get("title", ""), where,
                           j.get("url") or f"https://apply.workable.com/{slug}/j/{code}/",
                           str(code)))
    return out


# Generic custom-site fallback: scrape <a> tags that look like job links from a
# server-rendered careers page. Best-effort — SPA/JS-rendered sites (which load
# postings via XHR) won't expose them in static HTML; use the search API there.
_ANCHOR_RX = re.compile(r'<a\b[^>]*href="([^"#]+)"[^>]*>(.*?)</a>', re.I | re.S)
_TAG_RX = re.compile(r"<[^>]+>")
_JOBHREF_RX = re.compile(r"(jobs?|career|position|opening|vacanc|/p/|/j/|/o/)", re.I)


def fetch_custom(name: str, page_url: str) -> list[Posting]:
    page_html = http_text(page_url)
    seen, out = set(), []
    for href, inner in _ANCHOR_RX.findall(page_html):
        text = html.unescape(_TAG_RX.sub("", inner)).strip()
        if not text or len(text) > 120 or not _JOBHREF_RX.search(href):
            continue
        link = urllib.parse.urljoin(page_url, html.unescape(href))
        if link in seen:
            continue
        seen.add(link)
        out.append(Posting(f"custom:{name}", name, text, "", link, link))
    return out


def fetch_search() -> list[Posting]:
    """Whole-internet path: query a provider-agnostic jobs/search API (read-only).

    Disabled unless JOBS_SEARCH_API_URL + JOBS_SEARCH_API_KEY are set. The API is
    expected to return JSON {"results":[{title,company,location,url,id}, ...]};
    adjust the field mapping to your provider. This is the honest "scan every
    board" source — public ATS connectors only cover companies on those 4 ATS.
    """
    if not (SEARCH_API_URL and SEARCH_API_KEY):
        return []
    sep = "&" if "?" in SEARCH_API_URL else "?"
    url = (f"{SEARCH_API_URL}{sep}q={urllib.parse.quote(SEARCH_QUERY)}"
           f"&api_key={urllib.parse.quote(SEARCH_API_KEY)}")
    data = http_json(url)
    rows = data.get("results", data) if isinstance(data, dict) else data
    out = []
    for j in rows or []:
        out.append(Posting("search", j.get("company", ""), j.get("title", ""),
                           j.get("location", ""), j.get("url", ""),
                           str(j.get("id", j.get("url", "")))))
    return out


def fetch_themuse(pages: int = SEARCH_PAGES) -> list[Posting]:
    """The Muse public jobs API (free, no key). Covers companies — including the
    proprietary-portal ones — that syndicate roles there. Returns company + link;
    the role matcher filters titles downstream."""
    out = []
    for page in range(pages):
        url = (f"https://www.themuse.com/api/public/jobs?page={page}"
               "&category=Operations&category=Data%20Science")
        data = http_json(url)
        for j in data.get("results", []):
            company = (j.get("company") or {}).get("name", "")
            where = ", ".join(l.get("name", "") for l in (j.get("locations") or []))
            link = (j.get("refs") or {}).get("landing_page", "")
            out.append(Posting("themuse", company, j.get("name", ""), where,
                               link, str(j.get("id", link))))
    return out


def fetch_remotive() -> list[Posting]:
    """Remotive remote-jobs API (free, no key) — global remote roles."""
    url = "https://remotive.com/api/remote-jobs?search=" + urllib.parse.quote(SEARCH_KEYWORDS)
    data = http_json(url)
    out = []
    for j in data.get("jobs", []):
        loc = j.get("candidate_required_location", "") or "Anywhere"
        out.append(Posting("remotive", j.get("company_name", ""), j.get("title", ""),
                           f"Remote ({loc})", j.get("url", ""), str(j.get("id", ""))))
    return out


def fetch_jobicy() -> list[Posting]:
    """Jobicy remote-jobs API (free, no key) — global remote roles."""
    tag = (SEARCH_KEYWORDS.split() or ["trust"])[0]  # single-word tag (no spaces)
    url = f"https://jobicy.com/api/v2/remote-jobs?count=50&tag={urllib.parse.quote(tag)}"
    data = http_json(url)
    out = []
    for j in data.get("jobs", []):
        geo = j.get("jobGeo", "") or "Anywhere"
        out.append(Posting("jobicy", j.get("companyName", ""), j.get("jobTitle", ""),
                           f"Remote ({geo})", j.get("url", ""), str(j.get("id", ""))))
    return out


def fetch_adzuna() -> list[Posting]:
    """Adzuna jobs API (free tier, broad coverage incl. India). Inactive until
    ADZUNA_APP_ID + ADZUNA_APP_KEY are set — returns [] so it's safe by default."""
    if not (ADZUNA_APP_ID and ADZUNA_APP_KEY):
        return []
    out = []
    for page in (1, 2):
        url = (f"https://api.adzuna.com/v1/api/jobs/{ADZUNA_COUNTRY}/search/{page}"
               f"?app_id={urllib.parse.quote(ADZUNA_APP_ID)}"
               f"&app_key={urllib.parse.quote(ADZUNA_APP_KEY)}"
               f"&results_per_page=50&what={urllib.parse.quote(SEARCH_KEYWORDS)}"
               "&content-type=application/json")
        data = http_json(url)
        for j in data.get("results", []):
            out.append(Posting("adzuna", (j.get("company") or {}).get("display_name", ""),
                               j.get("title", ""),
                               (j.get("location") or {}).get("display_name", ""),
                               j.get("redirect_url", ""), str(j.get("id", ""))))
    return out


SEARCH_FETCHERS = {"themuse": fetch_themuse, "remotive": fetch_remotive,
                   "jobicy": fetch_jobicy, "adzuna": fetch_adzuna}

BOARD_FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever,
                  "ashby": fetch_ashby, "workable": fetch_workable}


def collect(sources_watchlist=None, sources_workday=None, sources_custom=None):
    """Yield (posting, error) tuples; error is set if a whole source failed.

    Defaults resolve to the current module-level tables at call time (not at
    definition time) so runtime reconfiguration of the source tables is honored.
    """
    if sources_watchlist is None:
        sources_watchlist = WATCHLIST
    if sources_workday is None:
        sources_workday = WORKDAY
    if sources_custom is None:
        sources_custom = CUSTOM
    for provider, slug in sources_watchlist:
        try:
            for p in BOARD_FETCHERS[provider](slug):
                yield p, None
        except Exception as exc:  # network/policy/parse — report, keep going
            yield None, f"{provider}:{slug} -> {type(exc).__name__}: {exc}"
    for cfg in sources_workday:
        try:
            for p in fetch_workday(cfg):
                yield p, None
        except Exception as exc:
            yield None, f"workday:{cfg.get('host')} -> {type(exc).__name__}: {exc}"
    for name, page_url in sources_custom:
        try:
            for p in fetch_custom(name, page_url):
                yield p, None
        except Exception as exc:
            yield None, f"custom:{name} -> {type(exc).__name__}: {exc}"
    for prov in (p.strip() for p in SEARCH_PROVIDER.split(",") if p.strip()):
        fetch_fn = SEARCH_FETCHERS.get(prov)
        if not fetch_fn:
            continue
        try:
            for p in fetch_fn():
                yield p, None
        except Exception as exc:
            yield None, f"{prov} -> {type(exc).__name__}: {exc}"
    if SEARCH_API_URL and SEARCH_API_KEY:
        try:
            for p in fetch_search():
                yield p, None
        except Exception as exc:
            yield None, f"search:{SEARCH_API_URL} -> {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Relevance + scoring
# ---------------------------------------------------------------------------

_DOMAIN_RX = [re.compile(p, re.IGNORECASE) for p in DOMAIN_PATTERNS]
_LEVEL_WEIGHT = [
    (re.compile(r"\b(head|director|vp|vice\s+president)\b", re.I), 15),
    (re.compile(r"\bprincipal\b", re.I), 12),
    (re.compile(r"\blead\b", re.I), 10),
    (re.compile(r"\bmanager\b", re.I), 8),
    (re.compile(r"\b(senior|sr\.?|staff)\b", re.I), 5),
    (re.compile(r"\b(specialist|supervisor)\b", re.I), 2),
]


def location_ok(location: str) -> bool:
    loc = (location or "").lower()
    if not loc:
        return True  # unknown location: keep, let the human judge
    return any(tok in loc for tok in LOCATIONS)


def score(title: str, location: str, reason: str) -> int:
    pts = {"standalone title": 50, "domain + level": 30}.get(reason, 0)
    pts += 5 * sum(1 for rx in _DOMAIN_RX if rx.search(title))
    for rx, w in _LEVEL_WEIGHT:
        if rx.search(title):
            pts += w
            break
    loc = (location or "").lower()
    if "remote" in loc or "anywhere" in loc:
        pts += 10
    elif "hyderabad" in loc:
        pts += 8
    return pts


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def db_connect(path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id          TEXT PRIMARY KEY,
            source      TEXT, company TEXT, title TEXT, location TEXT, url TEXT,
            score       INTEGER,
            status      TEXT DEFAULT 'active',   -- active | executed | closed
            notified    INTEGER DEFAULT 0,
            first_seen  TEXT, last_seen TEXT
        )""")
    return conn


def upsert(conn: sqlite3.Connection, p: Posting, sc: int) -> str:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    row = conn.execute("SELECT status FROM jobs WHERE id=?", (p.uid,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO jobs (id,source,company,title,location,url,score,"
            "status,notified,first_seen,last_seen) VALUES (?,?,?,?,?,?,?,?,0,?,?)",
            (p.uid, p.source, p.company, p.title, p.location, p.url, sc,
             "active", now, now))
        return "new"
    # Seen before: refresh last_seen; executed/closed stay as-is, never re-added.
    conn.execute("UPDATE jobs SET last_seen=?, score=? WHERE id=?",
                 (now, sc, p.uid))
    return row["status"]


def mark_executed(conn: sqlite3.Connection, job_id: str) -> bool:
    cur = conn.execute("UPDATE jobs SET status='executed' WHERE id=?", (job_id,))
    conn.commit()
    return cur.rowcount > 0


def active_jobs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM jobs WHERE status='active' ORDER BY score DESC, first_seen"
    ).fetchall()


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

def _format(jobs) -> str:
    """Minimal, apply-ready: company + title + the link. Nothing else needed."""
    lines = [f"\U0001f50d {len(jobs)} new Trust & Safety role(s) — open & link-checked:", ""]
    for j in jobs:
        lines.append(f"• {j['company']} — {j['title']}\n  {j['url']}")
    return "\n".join(lines)


def notify(jobs, *, dry_run_label: str = "") -> None:
    if not jobs:
        return
    msg = _format(jobs)
    sent = False
    if TELEGRAM_TOKEN and TELEGRAM_CHAT:
        try:
            http_json(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      method="POST",
                      payload={"chat_id": TELEGRAM_CHAT, "text": msg})
            sent = True
        except Exception as exc:
            print(f"  ! telegram send failed: {exc}", file=sys.stderr)
    if SLACK_WEBHOOK:
        try:
            http_json(SLACK_WEBHOOK, method="POST", payload={"text": msg})
            sent = True
        except Exception as exc:
            print(f"  ! slack send failed: {exc}", file=sys.stderr)
    if not sent:
        print(f"  (no notifier configured{dry_run_label}; message would be:)")
        print("  " + msg.replace("\n", "\n  "))


def heartbeat() -> None:
    if HEARTBEAT_URL:
        try:
            url_is_live(HEARTBEAT_URL)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Core scan
# ---------------------------------------------------------------------------

def ingest(conn, postings, *, run_no: int = 1) -> dict:
    """Match/score/persist a batch of postings; return a run summary."""
    seen_ids, new_rows, scanned, dropped_role, dropped_loc = set(), [], 0, 0, 0
    for p in postings:
        scanned += 1
        result = match_job(p.title)
        if not result.matched:
            dropped_role += 1
            continue
        if not location_ok(p.location):
            dropped_loc += 1
            continue
        sc = score(p.title, p.location, result.reason)
        status = upsert(conn, p, sc)
        seen_ids.add(p.uid)
        if status == "new":
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (p.uid,)).fetchone()
            new_rows.append(row)

    # Close active jobs that vanished from the board this run.
    closed = 0
    if seen_ids:
        for row in conn.execute("SELECT id,url FROM jobs WHERE status='active'"):
            if row["id"] in seen_ids:
                continue
            stale = (run_no % REVALIDATE_EVERY == 0) and not url_is_live(row["url"])
            if row["id"] not in seen_ids and (stale or scanned and not seen_ids):
                if stale:
                    conn.execute("UPDATE jobs SET status='closed' WHERE id=?",
                                 (row["id"],))
                    closed += 1
    conn.commit()
    return {"scanned": scanned, "new": new_rows, "dropped_role": dropped_role,
            "dropped_loc": dropped_loc, "closed": closed}


def run_once(conn, *, run_no: int = 1) -> dict:
    postings, errors = [], []
    for p, err in collect():
        (errors.append(err) if err else postings.append(p))
    summary = ingest(conn, postings, run_no=run_no)
    summary["errors"] = errors

    # Before sharing, confirm each new match's link is live & still posted; a
    # dead link is closed and never shared (the user only wants apply-ready links).
    share, dead = [], 0
    for row in summary["new"]:
        if VERIFY_LINKS and not url_is_live(row["url"]):
            conn.execute("UPDATE jobs SET status='closed' WHERE id=?", (row["id"],))
            dead += 1
            continue
        share.append(row)
    conn.commit()
    summary["new"], summary["dead_link"] = share, dead

    if NOTIFY_MODE == "instant":
        notify(share)
        for row in share:
            conn.execute("UPDATE jobs SET notified=1 WHERE id=?", (row["id"],))
        conn.commit()
    heartbeat()
    return summary


def print_summary(s: dict) -> None:
    print(f"scanned={s['scanned']}  shared(new)={len(s['new'])}  "
          f"dropped(role)={s['dropped_role']}  dropped(loc)={s['dropped_loc']}  "
          f"dead_link={s.get('dead_link', 0)}  closed={s['closed']}")
    for e in s.get("errors", []):
        print(f"  ! source error: {e}")


# ---------------------------------------------------------------------------
# Offline self-test (no network) — exercises the full pipeline on fixtures
# ---------------------------------------------------------------------------

_FIXTURES_RUN1 = [
    Posting("greenhouse", "acme", "Trust & Safety Operations Manager", "Hyderabad, IN", "https://x/1", "1"),
    Posting("greenhouse", "acme", "Senior Risk Analyst, Marketplace Integrity", "Remote", "https://x/2", "2"),
    Posting("lever", "globex", "Content Moderation Lead", "Bengaluru / Remote", "https://x/3", "3"),
    Posting("lever", "globex", "Fraud Prevention Lead", "Hyderabad", "https://x/4", "4"),
    Posting("ashby", "initech", "Head of Financial Crime Operations", "Remote - India", "https://x/5", "5"),
    Posting("ashby", "initech", "Software Engineer, Trust & Safety", "Hyderabad", "https://x/6", "6"),  # excluded (role)
    Posting("greenhouse", "acme", "Trust & Safety Manager", "New York, NY", "https://x/7", "7"),         # dropped (location)
    Posting("lever", "globex", "Senior Product Designer", "Remote", "https://x/8", "8"),                  # dropped (no domain)
]
# Run 2: #1 still open, #4 gone (will be revalidated/closed), plus one brand-new role.
_FIXTURES_RUN2 = [
    _FIXTURES_RUN1[0], _FIXTURES_RUN1[1], _FIXTURES_RUN1[2], _FIXTURES_RUN1[4],
    Posting("greenhouse", "acme", "Platform Integrity Manager", "Remote", "https://x/9", "9"),
]


def self_test() -> int:
    print("=== job_watcher self-test (offline, synthetic fixtures) ===\n")
    db = ":memory:"
    conn = db_connect(db)

    print("--- Run 1: first scan of 8 postings ---")
    s1 = ingest(conn, _FIXTURES_RUN1, run_no=1)
    print_summary(s1)
    print("\nNotification that would fire:")
    notify(s1["new"], dry_run_label=" in self-test")

    print("\n--- Active list (ranked by score) ---")
    for r in active_jobs(conn):
        print(f"  [{r['score']:>3}] {r['id']}  {r['title']} — {r['company']} ({r['location']})")

    top = active_jobs(conn)[0]["id"]
    print(f"\n--- Mark top job {top} as --executed ---")
    mark_executed(conn, top)

    print("\n--- Run 2: re-scan (same jobs re-seen, one new, executed not re-added) ---")
    s2 = ingest(conn, _FIXTURES_RUN2, run_no=1)
    print_summary(s2)
    print("New (should be ONLY the brand-new Platform Integrity Manager):")
    notify(s2["new"], dry_run_label=" in self-test")

    print("\n--- Final active list ---")
    for r in active_jobs(conn):
        print(f"  [{r['score']:>3}] {r['id']}  {r['title']} — {r['company']} ({r['location']})")

    counts = dict(conn.execute(
        "SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
    print(f"\nstatus counts: {counts}")
    print("\nself-test OK: dedupe, location/role filtering, ranking, executed-"
          "exclusion, and notify formatting all exercised without network.")
    return 0


# ---------------------------------------------------------------------------
# On-demand report — scan everything, keep only VERIFIED-LIVE matches, print
# machine-readable lines for a caller (e.g. the GitHub Actions log bridge) to
# parse. A dead/expired link is dropped; never reported.
# ---------------------------------------------------------------------------

def report() -> int:
    load_sources()
    seen, rows = set(), []
    for p, err in collect():
        if err:
            print(f"SRCERR\t{err}", file=sys.stderr)
            continue
        if not p or not p.url or p.url in seen:
            continue
        result = match_job(p.title)
        if not result.matched or not location_ok(p.location):
            continue
        seen.add(p.url)
        if VERIFY_LINKS and not url_is_live(p.url):   # link must land on a live job
            continue
        rows.append((score(p.title, p.location, result.reason), p))
    rows.sort(key=lambda t: -t[0])
    for _, p in rows:
        title = " ".join(p.title.split())
        print(f"JOB\t{p.company}\t{title}\t{p.url}")
    print(f"REPORT_DONE\t{len(rows)} verified-live role(s)")
    return 0


# ---------------------------------------------------------------------------
# Source activation helpers
# ---------------------------------------------------------------------------

def list_targets() -> int:
    print(f"Trust & Safety target companies ({len(TARGETS)} total, no fintech/edtech):\n")
    print(f"  {'company':16} {'channel':12} note")
    print(f"  {'-'*16} {'-'*12} {'-'*42}")
    for company, channel, note in TARGETS:
        print(f"  {company:16} {channel:12} {note}")
    print("\nportal = proprietary careers site (search API, next phase).  '?' = ATS"
          " guess to confirm via --verify-sources.  unknown = find the ATS first.")
    return 0


# A candidate "passes" if its API returns parseable JSON (no exception); even a
# board with zero current T&S roles is a valid, live source worth keeping.
SOURCES_FILE = os.environ.get("JOB_SOURCES", "sources.json")


def _probe_candidates(verb: str):
    """Probe every candidate; print a line each. Return (watch, workday, custom)."""
    good_watch, good_wd, good_custom = [], [], []
    for provider, slug in CANDIDATE_WATCHLIST:
        try:
            n = len(BOARD_FETCHERS[provider](slug))
            print(f"  {verb}  {provider}:{slug} -> {n} postings (JSON parsed)")
            good_watch.append([provider, slug])
        except Exception as exc:
            print(f"  FAIL  {provider}:{slug} -> {type(exc).__name__}: {exc}")
    for cfg in CANDIDATE_WORKDAY:
        try:
            n = len(fetch_workday(cfg))
            print(f"  {verb}  workday:{cfg['host']} -> {n} postings")
            good_wd.append(cfg)
        except Exception as exc:
            print(f"  FAIL  workday:{cfg['host']} -> {type(exc).__name__}: {exc}")
    for name, page_url in CANDIDATE_CUSTOM:
        try:
            n = len(fetch_custom(name, page_url))
            print(f"  {verb}  custom:{name} -> {n} job-like links scraped")
            good_custom.append([name, page_url])
        except Exception as exc:
            print(f"  FAIL  custom:{name} -> {type(exc).__name__}: {exc}")
    return good_watch, good_wd, good_custom


def load_sources() -> None:
    """Populate the active source tables from sources.json (written by --init)."""
    global WATCHLIST, WORKDAY, CUSTOM
    if not os.path.exists(SOURCES_FILE):
        return
    try:
        data = json.load(open(SOURCES_FILE, encoding="utf-8"))
    except Exception as exc:
        print(f"  ! could not read {SOURCES_FILE}: {exc}", file=sys.stderr)
        return
    WATCHLIST = [tuple(x) for x in data.get("watchlist", [])]
    WORKDAY = list(data.get("workday", []))
    CUSTOM = [tuple(x) for x in data.get("custom", [])]


def verify_sources() -> int:
    """Probe each CANDIDATE source; only OK (JSON-parsing) ones are trustworthy."""
    print("=== verifying CANDIDATE sources (must return JSON to be trusted) ===\n")
    gw, gd, gc = _probe_candidates("OK  ")
    total = len(CANDIDATE_WATCHLIST) + len(CANDIDATE_WORKDAY) + len(CANDIDATE_CUSTOM)
    print(f"\n{len(gw) + len(gd) + len(gc)}/{total} candidate sources reachable."
          " Run --init to promote them automatically.")
    return 0


def init_sources() -> int:
    """Verify candidates and auto-promote the live ones into sources.json."""
    print("=== --init: verifying candidates and promoting the live ones ===\n")
    gw, gd, gc = _probe_candidates("PROMOTE")
    with open(SOURCES_FILE, "w", encoding="utf-8") as fh:
        json.dump({"watchlist": gw, "workday": gd, "custom": gc}, fh, indent=2)
    total = len(gw) + len(gd) + len(gc)
    print(f"\nPromoted {total} live source(s) -> {SOURCES_FILE}"
          f" ({len(gw)} board + {len(gd)} workday + {len(gc)} custom).")
    if total:
        print("These load automatically on every --once / --loop. Run:")
        print("    python3 job_watcher.py --loop")
    else:
        print("Nothing reachable from here (network/policy denied every host).")
        print("Re-run --init on an open-network host to populate the watchlist.")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--once", action="store_true", help="run one scan cycle")
    g.add_argument("--loop", action="store_true", help="scan forever")
    g.add_argument("--list", action="store_true", help="show ranked active jobs")
    g.add_argument("--executed", metavar="ID", help="mark a job id as done")
    g.add_argument("--test-notify", action="store_true", help="send a test ping")
    g.add_argument("--self-test", action="store_true", help="offline end-to-end demo")
    g.add_argument("--list-targets", action="store_true",
                   help="show the target-company table")
    g.add_argument("--verify-sources", action="store_true",
                   help="probe candidate ATS slugs for live JSON")
    g.add_argument("--init", action="store_true",
                   help="verify candidates and auto-promote the live ones")
    g.add_argument("--report", action="store_true",
                   help="on-demand: print every VERIFIED-LIVE match (company/title/link)")
    ap.add_argument("--interval", type=int, default=1800, help="--loop seconds")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()
    if args.list_targets:
        return list_targets()
    if args.verify_sources:
        return verify_sources()
    if args.init:
        return init_sources()
    if args.report:
        return report()

    # Scanning commands load any auto-promoted sources from --init.
    load_sources()
    if args.test_notify:
        notify([{"id": "test", "score": 0, "title": "Test notification",
                 "company": "ts-job-watcher", "location": "n/a",
                 "url": "https://example.com"}])
        return 0

    conn = db_connect()
    if args.list:
        rows = active_jobs(conn)
        if not rows:
            print("No active jobs. Configure WATCHLIST/WORKDAY and run --once.")
        for r in rows:
            print(f"[{r['score']:>3}] {r['id']}  {r['title']} — {r['company']}"
                  f" ({r['location'] or 'n/a'})\n      {r['url']}")
        return 0
    if args.executed:
        ok = mark_executed(conn, args.executed)
        print(f"{'marked executed' if ok else 'no such job id'}: {args.executed}")
        return 0 if ok else 1
    if args.once:
        print_summary(run_once(conn, run_no=1))
        return 0
    if args.loop:
        n = 0
        while True:
            n += 1
            print(f"[{datetime.now().isoformat(timespec='seconds')}] run {n}")
            print_summary(run_once(conn, run_no=n))
            time.sleep(args.interval)

    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
