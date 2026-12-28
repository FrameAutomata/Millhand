"""How each role should be applied to, always the most cautious way that fits:

    python -m pipeline.apply_mode [--limit 25] [--min-score 4.0] [--force]

- **ask**: hold it until the person decides. A recruiter that doesn't name the
  employer, a contract role, or a posting that names one on the never-apply list.
- **packet**: the person applies by hand. LinkedIn, Indeed, a site whose terms ban
  automation, a form with a bot check, a login or an account, and anything that
  isn't known.
- **review**: an agent could fill the form in, and the person approves it.

Nothing here opens, fills in or sends a form. A site gets past "packet" only by
being in SYSTEMS with what was seen on its forms and in its terms, so a new or
changed site is a packet until somebody has looked. Each run writes a private list
to output/apply-modes/ and prints counts only."""
from __future__ import annotations

import argparse
import collections
import html
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from pipeline import cover_letters, employer_posting, form_answers, never_apply, role_select, search_config
from pipeline._batch_common import APPLY_MIN_SCORE, atomic_write_text
from pipeline.career_ops_map import areas
from pipeline.stdio import line_buffer_stdout
from pipeline.tracker_layout import career_ops_dir

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = Path("output") / "apply-modes"

ASK, PACKET, REVIEW = "ask", "packet", "review"
MODES = (ASK, PACKET, REVIEW)                # most cautious first


@dataclass(frozen=True)
class HiringSystem:
    """What was seen on one hiring system's public forms, and in its terms."""
    name: str
    hosts: tuple[str, ...]
    mode: str
    why: str
    quote: str = ""                          # the terms' own words, exact
    terms: str = ""                          # where they were read
    seen: str = "2026-12-27"

    @property
    def no_agent(self) -> bool:
        """Whether no agent is sent there: its terms ban automation, or its form checks
        for bots, usually out of sight. A login it can see, and stops at."""
        return self.mode == PACKET and (bool(self.quote) or self.why == _BOT)


def _barred(name: str, *hosts: str, why: str) -> HiringSystem:
    return HiringSystem(name, hosts, PACKET, why)


_BOT = "its application form has a bot check"
_LOGIN = "it wants a login or an account"

SYSTEMS = (
    HiringSystem("LinkedIn", ("linkedin.com",), PACKET, "LinkedIn bans automated activity",
                 "Use bots or other unauthorized automated methods to access the Services",
                 "https://www.linkedin.com/legal/user-agreement"),
    HiringSystem("Indeed", ("indeed.com",), PACKET, "Indeed bans automated applications",
                 "Use of any automation, scripting, or bots to automate the Indeed Apply process "
                 "outside of Indeed’s official vendors and tooling is prohibited.",
                 "https://www.indeed.com/legal"),
    HiringSystem("Manatal", ("careers-page.com",), PACKET, "its terms ban automated requests",
                 "Use the Manatal Services or any part or element thereof by means of programs that "
                 "send them automatic enquiries or requests, unless such program has been made "
                 "available by Manatal",
                 "https://www.manatal.com/terms-and-conditions"),
    _barred("Greenhouse", "greenhouse.io", "grnh.se", why=_BOT),
    _barred("Ashby", "ashbyhq.com", why=_BOT),
    _barred("Lever", "lever.co", why=_BOT),
    _barred("Workable", "workable.com", why=_BOT),
    _barred("SmartRecruiters", "smartrecruiters.com", why=_BOT),
    _barred("BambooHR", "bamboohr.com", why=_BOT),
    _barred("Rippling", "rippling.com", why=_BOT),
    _barred("Dayforce", "dayforcehcm.com", why=_BOT),
    _barred("Jobvite", "jobvite.com", why=_BOT),
    _barred("ADP", "adp.com", why=_BOT),
    _barred("Workday", "myworkdayjobs.com", "myworkdaysite.com", why=_LOGIN),
    _barred("Avature", "avature.net", why=_LOGIN),
    _barred("Oracle", "oraclecloud.com", why=_LOGIN),
    _barred("Paylocity", "paylocity.com", why="its terms could not be read"),
    _barred("HiringThing", "hiringthing.com", why="its terms could not be read"),
    # No check was seen on its forms: it says so itself.
    HiringSystem("Breezy", ("breezy.hr",), PACKET, _BOT,
                 "In Breezy, application forms come with bot prevention code built in.",
                 "https://breezy.hr/applicant-tracking-system", seen="2026-12-28"),
    HiringSystem("Zoho Recruit", ("zohorecruit.com",), REVIEW,
                 "its terms say nothing about automated applications",
                 terms="https://www.zoho.com/recruit/terms.html"),
)

# A recruiter hiring for somebody it doesn't name. "Our clients" alone is any vendor's.
_FOR_A_CLIENT = re.compile(
    r"\b(?:our|my) (?:direct |end )?client\b(?!['’]?s\b|[- ](?:facing|side|server|base))"
    r"|\bon behalf of (?:our|a|the|its) (?:\w+ )?client\b(?!s)"
    r"|\bpartner(?:ing|ed) with (?:an?|our|the) [^.]{0,100} to (?:hire|recruit|fill|find)\b"
    r"|\bclient of ours\b|\b(?:confidential|undisclosed) (?:client|employer|company)\b"
    r"|\bend[- ]client\b|\bhas an? (?:[\w-]+ ){0,3}client\b|(?:^|\n)\W{0,12}client(?: name| location| industry)?\W{0,4}:"
    r"|\bthe client is (?:(?:currently |actively )?(?:looking|seeking|searching|hiring)|an? (?:[\w-]+ ){0,4}"
    r"(?:company|bank|firm|organi[sz]ation|corporation|provider|insurer|retailer|leader|agency|startup))\b"
    r"|\b(?:our|my) customer\b[^.\n]{0,60} is (?:currently |actively )?(?:looking|seeking|searching|hiring)\b"
    r"|\b(?:hiring|recruiting|looking|seeking|searching|position|role|opening|opportunity|candidates?)\b[^.\n]{0,80}"
    r"\b(?:for|with|at) one of our (?:[\w-]+ ){0,3}clients\b", re.I)
_RECRUITER = re.compile(r"\b(?:staffing|recruit(?:ing|ers?|ment)|talent (?:partners|solutions|group)"
                        r"|search (?:group|partners)|placements?|manpower"
                        # Large ones whose names don't say it.
                        r"|teksystems|insight global|robert half|apex systems|kforce|randstad|adecco|akkodis|collabera"
                        r"|cybercoders|jobot|actalent|aerotek|experis|mastech|judge group|beacon hill|kelly services"
                        r"|michael page|harnham|diverse lynx|matlen silver|tandym|pyramid consulting)\b", re.I)
# Contract work is often for somebody other than the company that posts it. "Data
# contracts" and "government contractor" are not contract work.
_CONTRACT = re.compile(
    r"\bcontract[- ]to[- ](?:hire|perm\w*|full)|\bc2[ch]\b|\bcorp[- ]to[- ]corp\b"
    r"|\bw-?2 (?:only|contract\w*|basis|candidates?|role|position|rate)\b|\bon (?:our |a )?w-?2\b"
    r"|\b(?:\d+|one|two|three|six|nine|twelve|eighteen)\+?(?: ?(?:-|–|to) ?\d+)?[\s-]*(?:months?|weeks?|years?)"
    r"[\s-]+(?:\w+[\s-]+)?contract\b(?! with)"
    r"|(?<!not a )(?<!no )\bcontract (?:role|position|job|opportunity|assignment|duration|length|employment|basis|"
    r"engagement|with (?:the |a )?(?:possib|potential|option|extension))"
    r"|\b(?:employment|job|position|engagement|assignment) ?(?:type|status|term)s?\W{1,8}(?:[\w-]+\W{1,3}){0,2}contract\b"
    r"|\bduration\W{1,8}\d+\+?[- ](?:months?|weeks?)\b", re.I)
_CONTRACT_TITLE = re.compile(
    r"(?:^|[(\[\-–—|,/:])\s*(?:[\w-]+ ){0,2}contract(?:or)?(?: (?:position|role|job|only))?\s*(?:$|[)\]\-–—|,/])"
    r"|\bcontractor\s*(?:$|[(\[\-–—|,/])|\bw-?2\b|\bc2[ch]\b|\bcontract[- ]to[- ]", re.I)

# A posting that turns away applications sent by software.
_BOTS = re.compile(r"\b(?:bots?|auto[- ]?(?:apply\w*|appl\w+|submi\w+)|automated (?:applications?|submissions?|tools?|systems?|"
                   r"scripts?|means|software)|(?:mass|bulk)[- ]appl\w+|automation (?:tools?|software))\b", re.I)
_TURNED_AWAY = re.compile(r"\b(?:do not|don['’]t|refrain|avoid|never|no|not (?:be )?(?:permit|allow|accept|consider|review)\w*|"
                          r"prohibit\w*|disqualif\w*|reject\w*|ignored?|discard\w*|declin\w*)\b", re.I)
_APPLYING = re.compile(r"\b(?:appl(?:y|ying|icants?|ications?)|submissions?|submitted)\b", re.I)


@dataclass(frozen=True)
class Mode:
    mode: str
    why: str
    system: str = ""


def system_of(url: str) -> HiringSystem | None:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return None
    return next((s for s in SYSTEMS if any(host == h or host.endswith("." + h) for h in s.hosts)), None)


def _plain(jd: str) -> str:
    return re.sub(r"\\([^\w\s])", r"\1", html.unescape(jd or ""))        # JobSpy's Markdown escapes


def ask_first(company: str, title: str, jd: str, never=()) -> str:
    """Why the person should find out who the employer is before anything is sent, or ""."""
    text = _plain(jd)
    if never_apply.matches(company, never) or never_apply.matches(text, never):
        return "The posting names an employer on your never-apply list."
    if _RECRUITER.search(html.unescape(company or "")) or _FOR_A_CLIENT.search(text):
        return "It looks like a recruiter's posting. Check who the employer is first."
    if _CONTRACT_TITLE.search(html.unescape(title or "")) or _CONTRACT.search(text):
        return "It looks like a contract role. Check who you would be working for first."
    return ""


def bars_agents(jd: str) -> str:
    """The sentence of a posting that turns away applications sent by software, or
    written with AI, or ""."""
    text = re.sub(r"\*\*|__|`", "", _plain(jd))
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if _BOTS.search(sentence) and _TURNED_AWAY.search(sentence) and _APPLYING.search(sentence):
            return " ".join(sentence.split())[:300]
    return form_answers.bars_ai(jd)


def choose(company: str, jd: str, posting: employer_posting.Posting, never=(), *, title: str = "") -> Mode:
    """The one place a role's mode is picked. The first rule that holds back wins."""
    if why := ask_first(company, title, jd, never):
        return Mode(ASK, why)
    if not (jd or "").strip():
        return Mode(PACKET, "Its description could not be read, so check who the employer is.")
    if said := bars_agents(jd):
        return Mode(PACKET, f"The posting says: “{said}”")
    if posting.status != employer_posting.CONFIRMED:
        return Mode(PACKET, posting.reason)
    system = system_of(posting.url)
    if system is None:
        return Mode(PACKET, "The employer's site hasn't been checked for bot checks or rules on automation.")
    return Mode(system.mode, f"{system.name}: {system.why}.", system.name)


def agent_link(career_ops, job, never=()) -> str:
    """The employer's own posting of `job`, from what its kit last found, when a
    browser agent may be sent to it instead of the job board; else "". Not where
    the person should ask first, where the posting or the site's terms turn
    automation away, nor where the form checks for bots (`no_agent`). A login is no
    reason here: the agent stops at one and hands the role back (handoff's
    `handoff`)."""
    posting = employer_posting.saved(career_ops, job)
    if posting is None or posting.status != employer_posting.CONFIRMED:
        return ""
    system = system_of(posting.url)
    jd, _ = cover_letters.jd_for_job(career_ops, None, job, limit=None, fetch=False)
    if (system and system.no_agent) or not jd.strip() or ask_first(job.company, job.role, jd, never) or bars_agents(jd):
        return ""
    return posting.url


# ── the list ─────────────────────────────────────────────────────────────────

def run(career_ops: Path, *, limit: int = 25, min_score: float = APPLY_MIN_SCORE,
        force: bool = False, out_dir: Path | None = None) -> Path | None:
    jobs = role_select.select(career_ops, min_score=min_score, limit=limit or None)
    if not jobs:
        print(f"[modes] no open roles at {min_score} or higher")
        return None
    cfg = search_config.load_search_config()
    passes = [p for p in cfg.get("searches") or [] if isinstance(p, dict)]
    never = never_apply.listed(cfg)
    print(f"[modes] looking {len(jobs)} role(s) up at their employers")
    postings = employer_posting.find(career_ops, jobs, areas(passes), force=force)
    rows = []
    for job in jobs:
        posting = postings[job.num]
        jd, _ = cover_letters.jd_for_job(career_ops, None, job, limit=None, fetch=False)
        rows.append((job, posting, choose(job.company, jd, posting, never, title=job.role)))
    out = (out_dir or ROOT / OUT_DIR) / f"{datetime.now():%Y-%m-%d-%H%M%S}.md"
    atomic_write_text(out, _page(rows))
    for mode in MODES:
        why = collections.Counter(m.why for _, _, m in rows if m.mode == mode)
        print(f"[modes] {mode}: {sum(why.values())}")
        for reason, n in why.most_common():
            print(f"[modes]   {n:3} {reason}")
    print(f"[modes] the list, with names and links: {out}")
    return out


def _cell(text) -> str:
    return " ".join(html.unescape(str(text or "")).replace("|", "/").split())


def _page(rows) -> str:
    lines = [f"# How to apply, {datetime.now():%Y-%m-%d %H:%M}", ""]
    for mode, heading in ((ASK, "Your call first"), (REVIEW, "An agent could fill it in, for you to approve"),
                          (PACKET, "Apply by hand")):
        picked = [r for r in rows if r[2].mode == mode]
        lines += [f"## {heading} ({len(picked)})", ""]
        if picked:
            lines += ["| Score | Company | Role | Why | Employer's posting |", "|---|---|---|---|---|"]
        for job, posting, m in picked:
            link = posting.url or (f"maybe {posting.maybe}" if posting.maybe else "")
            lines.append(f"| {job.score} | {_cell(job.company)} | {_cell(job.role)} | {_cell(m.why)} | {_cell(link)} |")
        lines.append("")
    used = sorted({m.system for _, _, m in rows if m.system})
    lines += ["## What each site says", ""]
    for system in SYSTEMS:
        if system.name in used:
            said = f' "{system.quote}"' if system.quote else ""
            where = f" ({system.terms})" if system.terms else ""
            lines.append(f"- **{system.name}**, seen {system.seen}: {system.why}.{said}{where}")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Say how each top role should be applied to. Fills in and sends nothing.")
    ap.add_argument("--limit", type=int, default=25, help="how many of the best roles (0 for all)")
    ap.add_argument("--min-score", type=float, default=APPLY_MIN_SCORE)
    ap.add_argument("--force", action="store_true", help="look every role up again")
    args = ap.parse_args(argv)
    run(career_ops_dir(), limit=args.limit, min_score=args.min_score, force=args.force)
    return 0


if __name__ == "__main__":
    line_buffer_stdout()

    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    sys.exit(main())
