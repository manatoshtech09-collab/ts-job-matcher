"""Trust & Safety / Risk / Integrity job-title matcher.

Scans a stream of job postings and decides which ones are relevant to a
Trust & Safety, Platform Integrity, Fraud, or Risk Operations career, using a
layered set of compiled regular expressions.

Matching logic (applied per posting in the loop):

  1. EXCLUDE  -> if the title matches any exclude pattern, drop it outright.
  2. STANDALONE -> a title that matches a standalone pattern is a strong match
                   on its own (no seniority signal required).
  3. DOMAIN + LEVEL -> otherwise the title must hit both a domain keyword *and*
                       a seniority/level keyword to count as a match.
  4. Anything else is not a match.

Run as a script to scan the built-in sample list, or pipe titles in:

    python job_matcher.py                 # scan the demo postings
    python job_matcher.py --file jobs.txt # one title per line
    cat jobs.txt | python job_matcher.py  # one title per line on stdin
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from typing import Iterable, Iterator

# ---------------------------------------------------------------------------
# Pattern definitions
# ---------------------------------------------------------------------------

# Broad domain keywords. A hit here signals the role is in the right space, but
# on its own is not enough to match (it must be paired with a LEVEL signal).
DOMAIN_PATTERNS = [
    r"trust\s*(?:&|and)\s*safety", r"\bt&s\b", r"content\s+moderation",
    r"platform\s+integrity", r"marketplace\s+integrity", r"community\s+operations",
    r"\bfraud\b", r"\brisk\b", r"\bintegrity\b", r"\bsafety\b", r"\babuse\b",
    r"\bthreat\b", r"financial\s+crime", r"\bfincrime\b",
]

# Full role titles that are strong matches on their own.
STANDALONE_PATTERNS = [
    r"trust\s*(?:&|and)\s*safety\s+(?:operations\s+)?manager",
    r"trust\s*(?:&|and)\s*safety\s+(?:program\s+)?manager",
    r"trust\s*(?:&|and)\s*safety\s+lead", r"trust\s+operations\s+lead",
    r"safety\s+operations\s+manager", r"online\s+safety\s+operations\s+manager",
    r"platform\s+integrity\s+(?:manager|lead|operations)",
    r"integrity\s+operations\s+lead", r"abuse\s+prevention\s+manager",
    r"threat\s+mitigation\s+manager", r"content\s+risk\s+manager",
    r"policy\s+(?:operations|enforcement|strategy)\s+(?:&\s+operations\s+)?(?:manager|lead)",
    r"moderation\s+operations\s+manager", r"governance\s+operations\s+manager",
    r"risk\s+operations\s+manager", r"marketplace\s+risk\s+operations\s+manager",
    r"risk\s+decisioning\s+manager", r"risk\s+review\s+operations\s+lead",
    r"operational\s+risk\s+manager", r"fraud\s+operations\s+manager",
    r"fraud\s+risk\s+manager", r"fraud\s+prevention\s+lead",
    r"financial\s+crime\s+operations\s+manager",
]

# Seniority / level signals — MIDDLE MANAGEMENT AND UP only (team lead / team
# manager / operations manager onwards + aliases). Deliberately excludes
# individual-contributor levels (specialist, analyst, senior-without-manager):
# those are handled by EXCLUDE_PATTERNS so they don't slip through.
LEVEL_PATTERNS = [
    r"\bmanager\b", r"\bmgr\b",
    r"team\s+lead", r"team\s+manager", r"operations\s+manager",
    r"\blead\b", r"\bhead\b", r"\bdirector\b",
    r"senior\s+manager", r"associate\s+manager", r"assistant\s+manager",
    r"asst\.?\s+manager", r"deputy\s+manager", r"group\s+manager",
    r"\bprincipal\b", r"\bsupervisor\b", r"\bvp\b", r"vice\s+president",
    r"\bchief\b", r"general\s+manager", r"\bgm\b",
]

# Hard exclusions. A hit here drops the posting before any other check.
# Middle-management focus: screens out (a) individual-contributor / below-
# management levels, (b) wrong functions, and (c) off-niche manager titles.
# NOTE: bare "associate" is NOT excluded, so "Associate Manager" still passes.
EXCLUDE_PATTERNS = [
    # below middle management (ICs / frontline) — "specialist room not required"
    r"\bspecialist\b", r"\banalyst\b", r"\bcoordinator\b", r"\bagent\b",
    r"\bmoderator\b", r"\brepresentative\b", r"\badvisor\b",
    r"\bconsultant\b", r"\binvestigator\b", r"\breviewer\b",
    r"\bintern(ship)?\b", r"\bjunior\b", r"\bjr\.?\b", r"\bentry[\s-]level\b",
    r"\btrainee\b", r"\bapprentice\b", r"\bgraduate\b",
    r"\bcontract(or)?\b", r"\bfellow\b",
    # wrong function / off-niche
    r"\bsoftware\s+engineer\b",
    r"\b(software|backend|front[\s-]?end|full[\s-]?stack)\s+(developer|engineer)\b",
    r"\bdata\s+(engineer|scientist)\b", r"\bdevops\b", r"\bsre\b",
    r"\bqa\s+engineer\b", r"\bproduct\s+manager\b",
    r"\b(fx|foreign\s+exchange|treasury)\b",
    r"\bsales\b", r"\baccount\s+executive\b", r"\bbusiness\s+development\b",
    r"\bmarketing\b", r"\brecruit(er|ing)\b", r"\btalent\s+acquisition\b",
    r"\bcustomer\s+(support|service|success)\b", r"\bcsa\b",
    r"\baccountant\b", r"\bdesigner\b", r"\bresearcher\b",
    r"\bunpaid\b", r"\bvolunteer\b",
]


def _compile(patterns: Iterable[str]) -> list[re.Pattern[str]]:
    """Compile a list of pattern strings, case-insensitive."""
    return [re.compile(p, re.IGNORECASE) for p in patterns]


# Compile once at import time so the loop stays cheap per posting.
_DOMAIN = _compile(DOMAIN_PATTERNS)
_STANDALONE = _compile(STANDALONE_PATTERNS)
_LEVEL = _compile(LEVEL_PATTERNS)
_EXCLUDE = _compile(EXCLUDE_PATTERNS)


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

@dataclass
class MatchResult:
    """Outcome of evaluating one job title against the ruleset."""

    title: str
    matched: bool
    reason: str
    hits: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        mark = "MATCH " if self.matched else "skip  "
        detail = f" [{', '.join(self.hits)}]" if self.hits else ""
        return f"{mark} {self.title}  ->  {self.reason}{detail}"


def _first_hit(title: str, compiled: list[re.Pattern[str]]) -> str | None:
    """Return the pattern string of the first matching regex, or None."""
    for rx in compiled:
        if rx.search(title):
            return rx.pattern
    return None


def match_job(title: str) -> MatchResult:
    """Evaluate a single job title and return a MatchResult.

    The body of this function is the per-item logic the loop applies.
    """
    excluded = _first_hit(title, _EXCLUDE)
    if excluded:
        return MatchResult(title, False, "excluded", [excluded])

    standalone = _first_hit(title, _STANDALONE)
    if standalone:
        return MatchResult(title, True, "standalone title", [standalone])

    domain = _first_hit(title, _DOMAIN)
    level = _first_hit(title, _LEVEL)
    if domain and level:
        return MatchResult(title, True, "domain + level", [domain, level])

    if domain:
        return MatchResult(title, False, "domain hit but no seniority level", [domain])

    return MatchResult(title, False, "no domain match")


def scan_jobs(titles: Iterable[str]) -> Iterator[MatchResult]:
    """The pattern-matching loop: yield a MatchResult for every posting."""
    for title in titles:
        cleaned = title.strip()
        if cleaned:
            yield match_job(cleaned)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

SAMPLE_TITLES = [
    "Trust & Safety Operations Manager",
    "Senior Risk Analyst, Marketplace Integrity",
    "Content Moderation Lead",
    "Fraud Prevention Lead",
    "Platform Integrity Manager",
    "Software Engineer, Trust & Safety",     # excluded (engineering)
    "Trust & Safety Intern",                 # excluded (intern)
    "Risk Analyst",                          # domain only, no level
    "Senior Product Designer",               # no domain
    "Head of Financial Crime Operations",
    "Community Operations Specialist",
]


def _read_titles(path: str | None) -> list[str]:
    """Read titles from a file, stdin, or fall back to the demo list."""
    if path:
        with open(path, encoding="utf-8") as fh:
            return fh.readlines()
    if not sys.stdin.isatty():
        piped = sys.stdin.readlines()
        if any(line.strip() for line in piped):
            return piped
    return SAMPLE_TITLES


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--file", help="path to a file with one job title per line")
    parser.add_argument(
        "--matches-only", action="store_true",
        help="only print postings that matched",
    )
    args = parser.parse_args(argv)

    results = list(scan_jobs(_read_titles(args.file)))
    matched = 0
    for result in results:
        if result.matched:
            matched += 1
        if result.matched or not args.matches_only:
            print(result)

    print(f"\n{matched}/{len(results)} postings matched.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
