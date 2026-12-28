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
from urllib.parse import parse_qs, urlsplit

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
# The company itself, not "our client portal" or "a client manager".
_ITSELF = (r"(?=\W*$|\s*[,.;:()!?\n]| [-–—] | (?:in|that|who|which|has|based|located|to|on|near|with|at|of|wants?|seeks?|offers?|"
           r"requires?|is(?! (?:written|built)\b)|needs (?:an?|to|your|someone|help|\w+ed)|looking|seeking|hiring|find|hire|fill)\b)")
_FIRM = r"(?:company|startup|start-up|firm|bank|manufacturer|provider|employer|organi[sz]ation|agency|retailer|insurer)"
# "Our client provides ..." opens a recruiter's posting; "our client portal" doesn't.
_THEIR_THING = (r"(?:base|success|services?|portal|teams?|engagements?|onboarding|apps?|applications?|librar\w+|partners?|lists?|"
                r"rosters?|agreements?|relationships?|focus\w*|support|delivery|projects?|data|care|experience|managers?|"
                r"management|solutions?|portfolio|network|accounts?|work|side|server|needs (?:and|or|are|come|first))")
_IS_HIRING = r"(?:is|are) (?:currently |actively |now )?(?:looking|seeking|searching|hiring)\b"
_FOR_A_CLIENT = re.compile(
    rf"\b(?:our|my) (?:direct |end )?client{_ITSELF}|\bjoin our client['’]s\b"
    rf"|(?:^|[\n.!?:])\W{{0,6}}(?:our|my) (?:direct |end )?client(?= \w|\s?[—–])(?! {_THEIR_THING}\b)"
    rf"|\b(?:our|my) (?:[\w-]{{1,20}} ){{1,3}}client (?:{_IS_HIRING}|has an? (?:[\w-]{{1,20}} ){{0,2}}(?:opening|need)\b)"
    r"|\bon behalf of (?:one of our (?:[\w-]{1,20} ){0,3}clients\b"
    r"|(?:our|a|the|its) (?:[\w-]{1,20} ){0,3}(?:client\b(?!s)|partner company\b))"
    rf"|\bpartner(?:ing|ed) with an? (?![^.]{{0,30}}\b(?:team|manager)\b)[^.]{{0,100}} to (?:hire|recruit|fill|find)\b"
    rf"|\b(?:working|partnered|partnering) with an? (?:[\w&/-]{{1,20}},? ){{0,5}}{_FIRM}(?:,? (?:that|who|which)(?: is|['’]s)?| is)? "
    r"(?:(?:currently|actively|now) )?(?:looking|seeking|searching|hiring|to (?:hire|recruit|fill))\b"
    rf"|\b(?:hiring|recruit\w*|search\w*|posted) [^.\n]{{0,40}}\bon behalf of an? (?:[\w&/-]{{1,20}} ){{0,5}}{_FIRM}\b"
    r"|\bour partner company\b"
    r"|\bclient of ours\b|\b(?:confidential|undisclosed) (?:client|employer|company)\b(?! (?:information|data|records?|documents?))"
    r"|\b(?:to|for|with|at) (?:the|an?) end[- ]client\b"
    r"|\bhas an? (?:[\w-]{1,20} ){0,3}client (?:that|who|which|looking|seeking|hiring|needing|in)\b"
    r"|(?:^|\n)\W{0,12}(?:end[- ])?client(?: name| location| industry)?\W{0,4}:(?!\W{0,4}(?:react|vue|angular|typescript|"
    r"javascript|html|ios|android|swift|kotlin|flutter|web|c#|\.net)\b)"
    r"|\bthe client is an? (?:[\w-]{1,20} ){0,4}(?:company|bank|firm|organi[sz]ation|corporation|provider|insurer|retailer|"
    r"leader|agency|startup)\b"
    rf"|(?:^|[\n.!?:])\W{{0,6}}(?:(?:the|a|one of our (?:[\w-]{{1,20}} ){{0,3}}) ?)?clients?\b(?:,[^,.\n]{{1,60}},)? {_IS_HIRING}"
    rf"|\b(?:our|my) customer(?:,[^.\n]{{1,60}},| in [^,.\n]{{1,30}})? {_IS_HIRING}"
    r"|\b(?:hiring|recruiting|looking|seeking|searching|candidates?|opening|(?:immediate|urgent) need|opportunity|"
    r"(?:position|role)(?!,? you))\b[^.\n]{0,80}"
    r"\b(?:for|with|at) (?:one of our (?:[\w-]{1,20} ){0,3}clients\b|(?:an?|its|their|our) (?!web|mobile|desktop|api|email)"
    rf"(?:[\w-]{{1,20}} ){{0,3}}client{_ITSELF})", re.I)
_RECRUITER = re.compile(r"\b(?:staffing|recruit(?:ing|ers?|ment)|talent (?:partners|solutions|group|acquisition)|executive search"
                        r"|search (?:group|partners)|placements?|manpower(?:group)?"
                        # Large ones whose names don't say it.
                        r"|teksystems|insight global|robert half|apex systems|kforce|randstad|adecco|akkodis|collabera"
                        r"|cybercoders|jobot|jobgether|actalent|aerotek|experis|mastech|judge group|beacon hill|kelly services"
                        r"|michael page|harnham|diverse lynx|matlen silver|tandym|pyramid consulting)\b"
                        r"|\btalent\W*$|^\W*confidential(?: (?:company|client|employer))?\W*$", re.I)

# Contract work is often for somebody other than the company that posts it. "Contract
# negotiation experience", "a government contractor" and "no C2C" are not contract work.
_LENGTH = (r"(?:\d{1,2}|one|two|three|six|nine|twelve|eighteen)\+?(?: ?(?:-|–|to) ?\d{1,2}\+?)?[ -]{0,3}"
           r"(?:months?|weeks?|years?)")
_CONTRACT = re.compile(
    r"\bcontract[- ]to[- ](?:hire|perm\w*|full)|\b(?:c2[ch]|corp[- ]to[- ]corp)\b"
    r"(?!(?:(?!\b(?:but|accepted|welcome|ok)\b)[^.\n]){0,60}"
    r"\b(?:not|cannot|can['’]t|won['’]t|unable|declined|ignored|rejected)\b(?! (?:to )?sponsor))"
    r"|\bw-?2 contract\w*"
    rf"|(?<!our )\b{_LENGTH}[ -]{{1,3}}(?:(?!of\b|federal\b|government\b)\w{{1,20}} )?contract\b"
    r"(?! (?:management|negotiat|administ|law|review|draft|compliance|lifecycle|experience|work|writing))"
    r"|\b(?:long|short|fixed)[- ]term contract\b"
    r"|(?<!independent )\bcontract(?:or)? (?:role|position|job|opportunity|assignment|employment|basis|engagement)\b"
    rf"|\bcontract (?:length|duration|term|period)(?: is| will be|\W{{1,3}})\W{{0,3}}(?:up to |about )?{_LENGTH}\b"
    r"|\bthis is an? (?:(?:(?:full|part)[- ]time|remote|hybrid),? )?(?:contract(?=\s*(?:$|[.,;!(\n]))|temporary (?:role|position|job))\b"
    r"|\bcontract with (?:the |a )?(?:possib|potential|option|extension)"
    r"|\b(?:role|position|job|opening|opportunity) is an? contract\b"
    # Not a privacy notice's "employment or an independent contractor role".
    r"|(?<!or an )\bindependent contractor (?:\(1099\) )?(?:role|position|job|basis|opportunity|engagement)\b"
    r"|\b1099 (?:contract\w*|role|position|basis|only)\b"
    r"|(?<!or )\bas (?:an? )?(?:independent|hourly|1099) contractors?\b"
    r"|\bfreelance,? (?:[\w-]{1,20} ){0,2}(?:role|position|opportunity|basis|contract|project)\b"
    r"|\ba contract (?!testing|management|administration|lifecycle|negotiation|compliance|review)"
    r"(?:(?!(?:between|signed|by|for|with|the|to|and|of|from|that)\b)[\w.+#/-]{1,20} ){0,3}"
    r"(?:developer|engineer|designer|scientist|architect|programmer)\b"
    r"|\bwe(?:['’]re| are) (?:looking for|seeking|hiring) an? (?:[\w-]{1,20} ){0,2}contractor\b"
    r"|\btemp(?:orary)?[- ]to[- ](?:hire|perm\w*)"
    # A label's value, each word starting on a letter so that a row of dashes is read once.
    r"|(?:\b(?:employment|contract|job|position|engagement|assignment) ?(?:type|status|term|category)s?"
    r"|(?:^|[\n|])\W{0,12}(?:role |work )?type)\W{0,3}[:\-–—|\n\t]\W{0,6}"
    r"(?:(?!(?:permanent|open-ended|unlimited) contract|(?:no|not|non)\b)\w[\w-]{0,30}[^\w.\n]{1,3}){0,2}"
    r"(?:contract(?:or)?|freelance|temp(?:orary)?|fixed[- ]term|1099)\b"
    r"|(?:^|[\n|])\W{0,12}position\W{1,8}contract\b(?=\s*(?:$|[\n|(,;/]))"
    rf"|(?:^|\n)\W{{0,12}}(?:contract|duration|(?:assignment|engagement) (?:length|duration))\W{{1,8}}(?:{_LENGTH}|long[- ]term)\b", re.I)
# W2 is how any employee is paid, so it says contract work only beside an hourly rate,
# or in a sentence that doesn't call the job permanent or full-time.
_W2 = re.compile(r"\bw-?2 (?:only|basis|candidates?|role|position|rate)\b|\bon (?:our |a )?w-?2\b"
                 r"|(?:/ ?|\bper )h(?:ou)?r\b[^.\n]{0,20}\bw-?2\b", re.I)
_PERMANENT = re.compile(r"\b(?:full[- ]time|permanent|direct[- ]hire)\b", re.I)
_HOURLY = re.compile(r"\b(?:contract\w*|temporary|hourly)\b|(?:/ ?|\bper )h(?:ou)?r\b", re.I)
_REFUSED = re.compile(r"\b(?:no|not|never|cannot|can['’]t|don['’]t|doesn['’]t|won['’]t|without|unable|signed|won|awarded)\b"
                      r"[^.\n]{0,40}$|\b(?:holds?|support(?:s|ing)?|part of) (?:an?|the|our) (?:new )?$", re.I)
# These are refused in a list; anything else only by the word beside it: "No C2C, W2 only".
_LISTED = re.compile(r"c2|corp|1099|contract[- ]to", re.I)
_CONTRACT_TITLE = re.compile(
    r"(?:^|[(\[\-–—|,/:;])\s*(?:[\w+-]{1,20} ){0,2}(?<!smart )(?<!data )(?<!general )(?<!government )(?<!federal )(?<!defense )"
    r"(?:contract(?:or)?|freelance|temp(?:orary)?|fixed[- ]term)"
    r"(?: (?:position|role|job|only|opportunity|assignment))?"
    rf"(?: {_LENGTH})?\s*(?:$|[()\[\]\-–—|,/:;])|\b{_LENGTH}[ -]{{1,3}}contract\b"
    r"|\b(?:developer|engineer) contract\s*$|^freelance (?!marketplace|platform|payments)|^temporary (?!works\b|staff|labou?r|housing)"
    r"|^(?:(?:remote|senior|junior) )?contract (?=(?:[\w.+#/-]+ ){0,3}"
    r"(?:developer|engineer|analyst|designer|scientist|consultant|architect|programmer|writer)\b)"
    r"(?!testing|management|administration|lifecycle|negotiation|compliance|engineer\b|analyst\b)"
    r"|(?<!general )(?<!government )(?<!federal )(?<!defense )\bcontractor\s*(?:$|[(\[\-–—|,/])"
    r"|\bw-?2\b|\bc2[ch]\b|\b1099\b|\b(?:contract|temp(?:orary)?)[- ]to[- ]", re.I)


def _refused(text: str, m: re.Match) -> bool:
    before = text[max(0, m.start() - 60):m.start()]
    if re.search(r"\b(?:for|with|on) (?:this|the) $", before, re.I):      # "No sponsorship for this contract role"
        return False
    # "No sponsorship, contract to hire" refuses one thing, "No C2C, 1099 or agencies" all three.
    alone = before.endswith((", ", "; ")) and re.match(
        r"\W*$|\s*[.!\n]| (?:accepted|welcome|ok|only)\b", text[m.end():m.end() + 20], re.I)
    if alone or not _LISTED.match(m[0]):
        before = re.split(r"[,;/|]| [-–—] ", before)[-1]
    return bool(_REFUSED.search(before))


def _sentence(text: str, at: int) -> str:
    text, at = text[max(0, at - 300):at + 300], min(at, 300)       # a stranger's text may have no full stop
    start = max(text.rfind(c, 0, at) for c in ".!?\n") + 1
    ends = [e for e in (text.find(c, at) for c in ".!?\n") if e >= 0]
    return text[start:min(ends, default=len(text))]


def _contract_work(title: str, text: str) -> bool:
    """Whether a posting is for contract work, from its title or its wording."""
    if _CONTRACT_TITLE.search(title) and not re.search(r"\bno c2[ch]\b", title, re.I) and not (
            _PERMANENT.search(title) and not _HOURLY.search(title)):
        return True
    if any(not _refused(text, m) for m in _CONTRACT.finditer(text)):
        return True
    return any(not _refused(text, m)
               and (_HOURLY.search(said := _sentence(text, m.start())) or not _PERMANENT.search(said))
               for m in _W2.finditer(text))


# A posting that turns away applications sent by software, or written by it.
_SENT = r"(?:applications?|submissions?|applicants?|entries)"
_BY_SOFTWARE = (r"(?:bots?|auto[- ]?(?:apply|appl\w+|submi\w+)(?: (?:tools?|bots?|services?|software))?|"
                r"AI(?:[- ](?:assisted|powered))? (?:agents?|tools?|assistants?)|"
                r"AI(?!(?:/ML)? (?:experience|expertise|background|knowledge|skills)\b)|"
                r"automated (?:\w+ )?(?:agents?|tools?|systems?|scripts?|services?|means|software|methods?|process(?:es)?)|"
                r"automation(?: tools?| software)?|scripts?)")
_NO = (r"(?:do not|don['’]t|cannot|can['’]t|can not|will not|won['’]t|refrain from|never|not (?:be )?(?:permit|allow|accept|consider|"
       r"review|welcome)\w*|unable to|prohibit\w*|forbid\w*|ban(?:s|ned)?|disqualif\w*|reject(?:ed|s)?|ignored?|discard(?:ed)?|"
       r"aren['’]t (?:permit|allow|accept|consider|welcome)\w*|declined?|removed|deleted|"
       r"discourag\w*|avoid|blocked|flagged|(?:we|be|are) (?:filter|screen|weed)(?:ed)? out)")
_BY_AI = r"(?:AI|machine|computer|bot)[- ](?:generated|written|submitted|assisted|created)"
_SOFT = (rf"(?:(?:automated|auto-?(?:submitted|applied)|bots?|mass|bulk) (?:job )?{_SENT}"
         rf"|{_BY_AI} (?:{_SENT}|r[eé]sum[eé]s?|cover letters?|responses?|answers?)"
         rf"|(?:{_SENT}|r[eé]sum[eé]s?|cover letters?) (?:\w+ ){{0,5}}{_BY_AI}|automated application tools?"
         rf"|(?:mass|bulk)[- ]apply\w*|{_SENT} (?:(?:that|which) (?:are|were|is|was) (?:\w+ )?|found to be )?(?:\w+ ){{0,2}}"
         rf"(?:by|with|using|from|through|via) (?:an? |any )?{_BY_SOFTWARE}"
         rf"|{_BY_SOFTWARE} (?:\w+ ){{0,2}}"
         r"(?:to apply(?=\W*$|[.,;:)]| (?:to|for|here|on|is|are|will|or|and|with|at|through)\b)"
         r"|to (?:submit|complete|fill (?:in|out)|send|write)(?: (?:your|an|the|this|job|their|any|multiple))? applications?"
         r"|(?:when|while|for|in) (?:(?:your|this|the|an?|job) )?(?:applying|submitting|(?<!for )applications?))"
         r"|auto[- ]?apply\w*)")
_NO_SOFTWARE = re.compile(rf"\b{_NO}\b[^.\n]{{0,60}}\b{_SOFT}\b|\b{_SOFT}\b[^.\n]{{0,60}}\b{_NO}\b"
                          rf"|\bno (?:{_SOFT}|bots?)\b(?! make| decid)"
                          rf"|\b(?:do not|don['’]t) apply (?:using|with|through|via) (?:an? |any )?{_BY_SOFTWARE}\b"
                          r"|\bif you(?: are|['’]re) an? (?:(?:AI|automated) (?:agent|bot|assistant|model|tool|system)|AI(?=,)|bot|LLM)(?!\w)"
                          r"[^.\n]{0,40}\b(?:do not|don['’]t) apply\b", re.I)
# The employer's own tools, unless they are there to catch applicants'.
_THEIR_OWN = re.compile(r"\bwe (?:do not |don['’]t |never |also |may |only )?use "
                        r"(?:\w+ ){0,2}(?:AI|artificial|automat\w+|bots?|scripts?)\b"
                        r"(?![^.\n]{0,60}\b(?:detect|identif|flag)\w*)", re.I)


@dataclass(frozen=True)
class Mode:
    mode: str
    why: str
    system: str = ""


# Greenhouse and Ashby show their form on the employer's own site too, and mark the link.
_EMBEDDED = {"gh_jid": "greenhouse.io", "ashby_jid": "ashbyhq.com"}


def system_of(url: str) -> HiringSystem | None:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    asked = parse_qs(parts.query)
    host = next((h for name, h in _EMBEDDED.items() if name in asked), host)
    return next((s for s in SYSTEMS if any(host == h or host.endswith("." + h) for h in s.hosts)), None)


def _plain(jd: str) -> str:
    """A description without the Markdown JobSpy writes it in."""
    return re.sub(r"\*\*|__|`", "", re.sub(r"\\([^\w\s])", r"\1", html.unescape(jd or "")))


def ask_first(company: str, title: str, jd: str, never=()) -> str:
    """Why the person should find out who the employer is before anything is sent, or ""."""
    text = _plain(jd)
    if never_apply.matches(company, never) or never_apply.matches(text, never):
        return "The posting names an employer on your never-apply list."
    if _RECRUITER.search(html.unescape(company or "")) or _FOR_A_CLIENT.search(text):
        return "It looks like a recruiter's posting. Check who the employer is first."
    if _contract_work(html.unescape(title or ""), text):
        return "It looks like a contract role. Check who you would be working for first."
    return ""


def bars_agents(jd: str) -> str:
    """The sentence of a posting that turns away applications sent by software, or
    written with AI, or ""."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", _plain(jd)):
        if _NO_SOFTWARE.search(sentence) and not _THEIR_OWN.search(sentence):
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
