"""Screen filtered_jobs.csv for liveness AND backfill missing job descriptions.

Runs between filter and bridge. Controlled by the `screen:` section in
config/search.yml.

  screen:
    liveness: false          # HTTP liveness check (default: false)
    liveness_timeout: 8      # per-request timeout in seconds (default: 8)

When liveness is on, the same HTTP response is also mined for a job
description. Any job row whose `description` column is empty (typical for
LinkedIn when `linkedin_fetch_description: false` in the scrape config) gets
populated from the page body before bridge runs. This lets us scrape LinkedIn
without paying for a per-job description fetch on thousands of jobs that get
filtered out — we only fetch for the ~dozens that survive scoring.

Liveness logic is a Python port of career-ops/liveness-core.mjs. When
disabled (or `screen:` is absent) the stage is a no-op.
"""

import functools
import html
import importlib.util
import itertools
import re
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlsplit, urlunsplit

from pipeline.stdio import line_buffer_stdout

# A stdlib leaf at import time, so the UI's import of this module stays light.
from pipeline import net_guard

# remote_signal rather than pipeline.filter, which owns the same guard's first
# pass: filter pulls yake and pandas, which this stage never needs.
from pipeline import remote_signal
from pipeline.rowio import read_rows, write_rows

ROOT = Path(__file__).resolve().parent.parent
FILTERED_PATH = ROOT / "output" / "filtered_jobs.csv"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# ── Liveness patterns (port of career-ops/liveness-core.mjs) ─────────────────

# Every pattern here, and every one extract_description runs, is run on a whole
# fetched page — up to screen's 5 MB cap on the guarded fetch, and with no cap
# on the unguarded one — and Python's `re` holds the GIL for the whole of one
# search, so a pattern that takes quadratic time on some page freezes the
# process for as long as it runs, past every deadline the fetch has. Each is
# therefore written to run in time linear in the page: where the upstream
# pattern lets a gap run to the end of the sentence from every start
# (`job[^.!?\n]*no longer open` on a page that says "job" a million times), the
# gap may not cross the next start (`(?:(?!job)...)*?`), which matches exactly
# the same pages, since a match from an earlier "job" is also one from the last
# before "no longer open". `TestLinearInThePage` holds them to it.

# What says a posting is closed. These read the page's visible text a line at a
# time (`_page_lines`), and `_stated_closure` decides whether a match is the
# page saying so: a live description uses the same words ("open until the
# position has been filled", "this role no longer requires a degree", "no
# longer available to agencies"), and a closure read there hides a live role
# for good.
_NOUN = r"(?:job|position|role|posting|listing|opening|vacancy|requisition|advert(?:isement)?)"
_POSTING = rf"{_NOUN}(?: (?:posting|listing|opening|advert))?"
# "This position is filled by a nurse who ..." says who does the job, unless it goes
# on to a hire (career-ops' IS_FILLED_BY_GUARD).
_GONE = (r"(?:(?!is filled by\b(?! (?:(?:(?:an?|the|our) )?(?:internal|external|successful|another|other|candidates?|applicants?|hires?)"
         r"|(?:someone|(?:an? |the )?(?:person|people|individual)) (?:(?:who|that) (?:has |have )?(?:accepted|signed) (?:our|the|an?) (?:job )?(?:offer|contract)"
         r"|(?:(?:whom?|that) )?we (?:have )?(?:hired|selected|chose|chosen|appointed|interviewed)))\b))"
         r"(?:is|was|has|have)(?: been)?(?: now)?"
         r" (?:closed|filled|removed|withdrawn|expired|unavailable)"
         r"|(?:(?:is|was) )?no longer (?:exists?|hiring|recruiting"
         r"|(?:being )?(?:available|open|active|valid|vacant|live|current|offered|advertised"
         r"|recruited|posted|listed)"
         r"|(?:accepting|taking)(?: new| job)* (?:applications?|applicants?|candidates?)))")
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
_HARD_EXPIRED = [
    # "The" needs "you are looking for": a recruiter's description says "make
    # sure the role is filled" and a contractor's "the job is closed out".
    re.compile(rf"\bthis {_POSTING} {_GONE}", re.I),
    re.compile(rf"\bthe {_POSTING} you(?:.re| are) [\w ]{{1,30}}? for {_GONE}", re.I),
    re.compile(rf"^job(?: (?:posting|listing|opening))? {_GONE}", re.I | re.M),
    re.compile(r"job (?:is )?no longer available", re.I),
    re.compile(r"job posting has expired", re.I),
    re.compile(r"job(?:(?!job)[^.!?\n])*?no longer open", re.I),
    re.compile(r"position has been filled(?: with)?", re.I),
    re.compile(r"no longer accepting (?:new )?applications", re.I),
    re.compile(rf"applications?(?: for (?:this|the) {_POSTING})?(?: (?:have|are|is))?(?: now)? closed", re.I),
    re.compile(r"job (?:listing )?not found", re.I),
    re.compile(r"the page you are looking for doesn.t exist", re.I),
    re.compile(r"diese stelle (?:ist )?(?:nicht mehr|bereits) besetzt", re.I),
    re.compile(r"offre (?:expir[eé]e|n.est plus disponible)", re.I),
]

# A date alone says nothing about what closed ("our clinics are closed on
# December 25"): the line has to start with it, or name the posting or the day
# it was posted just before. What stands before is looked at only where the
# wording is found (`_closed_on`): one pattern for both was tried from every
# character of the page, and cost more than any other here.
_CLOSED_ON_RE = re.compile(
    rf"closed on (?:\d{{1,2}} {_MONTH}|{_MONTH} \d{{1,2}}|\d{{4}}-\d\d-\d\d)", re.I)
_NAMES_POSTING_RE = re.compile(
    rf"(?:\bposted [\w ,/-]{{0,20}}\d |\b(?:{_NOUN}|applications?)\b"
    rf"(?:(?! (?:will|to|may|might|should|would|{_NOUN}|applications?)\b)[^.!?\n]){{0,40}}? )\Z", re.I)
_NAMES_POSTING_MAX = 60     # more than its longest match, "advertisement" and 41 characters

# A clause that says when or on what condition, up to ten words of it: what it
# holds has not happened. A clause stops at the next one, so each word is read
# once. The lookahead is the first letter of each word in _CONDITION: it says
# nothing new, and spares trying them all at every other word of the page.
_CONDITION = (r"(?:until|till|once|when|whenever|after|before|unless|if|whether|as soon as"
              r"|in case|in the event)")
_CONDITION_RE = re.compile(
    rf"\b(?=[abiotuw][a-z]){_CONDITION}(?: (?!{_CONDITION}\b)[^\s.,;:!?…|•·]+){{1,10}}", re.I)

# What may follow closure wording that closes the posting to nobody, or only to
# some: a question, a longer word ("closed-loop"), or a place, channel or group
# ("available in London", "applications via email", "open to agencies"), unless
# it names everybody ("open to new applicants"), the posting itself, the site it
# is on ("available on our website") or a date.
_GROUP = r"(?:applications?|applicants?|candidates?|anyone|everyone|public)"
_SOME_OF = r"(?: (?:in|from|who|that|with|without|within|outside|based|living|located|only)\b)"
_LIMITED_RE = re.compile(
    r"-?\w| ?\?| (?:remotely|hybrid|onsite)\b| by (?:e-?mail|mail|post|phone|fax)\b"
    rf"| for (?:(?:external|internal) {_GROUP}\b|{_GROUP}{_SOME_OF})"
    r"| (?:in|on|at|near|via|through|using|to|from|with|outside)\b"
    rf"(?! (?:\d|{_MONTH} \d|this (?:time|moment)\b|(?:this|the) {_POSTING}\b|any channel\b|apply\b"
    r"|(?:this|our) (?:\w+ )?(?:site|website|system)\b"
    rf"|(?:(?:any|all|new|job|further|the) )*{_GROUP}\b(?!{_SOME_OF})))", re.I)

_LISTING_PAGE = [
    # Started only at the first digit of a run, which matches the same pages:
    # from every digit, `\d+` would rescan the rest of a run of them.
    re.compile(r"(?<!\d)\d+\s+jobs?\s+found", re.I),
    re.compile(r"search for jobs page is loaded", re.I),
]

# A closed posting's URL signal. `error=true` is the generic redirect; LinkedIn
# 302s a closed /jobs/view/ human page to a search page tagged
# `expired_jd_redirect` (the non-guest fallback path still sees this).
_EXPIRED_URL = re.compile(r"[?&]error=true|expired_jd_redirect", re.I)

# HTTP statuses that mean "LinkedIn rate-limited / sign-in-walled this fetch",
# not "the posting is gone". A burst of guest-endpoint fetches trips the per-IP
# limiter, which answers 403/429/999 with the same anti-bot sign-in chrome a
# real live JD carries — so this is decided on STATUS, never body, and must
# resolve to `throttled` (couldn't read it), never active/expired.
_THROTTLE_STATUSES = frozenset({403, 429, 999})

# Anti-bot interstitials (Cloudflare "Just a moment...", hCaptcha walls) render
# a short challenge page INSTEAD of the posting — and serve it with HTTP 200,
# so the status check above never sees them. Without this the body is short and
# carries no apply control, so it falls through to `insufficient content` and is
# recorded `expired` — which screen writes to scan-history.tsv as
# `screened-dead`, permanently filtering out a live job. Upstream's
# liveness-core.mjs added the same guard for the same reason.
#
# These are matched against the WHOLE page, including a real JD's prose, so they
# are spelled to be unambiguous: "Ray ID" needs Cloudflare's hex id after it (an
# ML-infra JD can say "Ray" on its own), and the check runs only after the apply
# control has had its say — a posting that says "it takes just a moment to
# apply" is a live posting, and a challenge page never carries an apply control.
# A false positive here is not free: `throttled` holds the row every run, so the
# job is never evaluated at all.
_BOT_CHALLENGE = [
    re.compile(r"just a moment\s*(\.{3}|…|</title>)", re.I),
    re.compile(r"performing security verification", re.I),
    re.compile(r"checking your browser before", re.I),
    re.compile(r"verify you are (a |not a )?human", re.I),
    re.compile(r"enable javascript and cookies to continue", re.I),
    re.compile(r"attention required(?:(?!attention required).)*?cloudflare", re.I),
    re.compile(r"\bray id:?\s*[0-9a-f]{8,}", re.I),
    re.compile(r"\bcf-ray\b", re.I),
    re.compile(r"please complete the security check", re.I),
]

# A server-side failure is the site being broken, not the posting being gone.
# 5xx bodies are short error pages with no apply control, so they used to reach
# the `insufficient content` branch and be recorded `expired` — the same
# permanent, irreversible outcome as a real 404, for what is usually a blip.
# Resolved `throttled` rather than `uncertain` for the same reason a wall is:
# `uncertain` KEEPS the row, and the caller then mines the body it has for a
# missing description — so an nginx error page would become the job description
# and go to the evaluator as one. `throttled` holds the row for the next run.
_SERVER_ERROR_MIN = 500

# classify_each retries a throttled fetch this many times (a transient limit may
# clear on a re-fetch) with linear backoff between attempts.
_THROTTLE_RETRIES = 2
_THROTTLE_BACKOFF = 1.5

# The three `throttled` verdicts that will NOT clear on a prompt retry. Named
# once and spliced into the reasons below, so the reason text and this list
# cannot drift apart.
_R_SERVER_ERROR = "server error"
_R_BOT_CHALLENGE = "anti-bot challenge"
_R_UNREADABLE = "insufficient content"
_PERSISTENT_THROTTLES = (_R_SERVER_ERROR, _R_BOT_CHALLENGE, _R_UNREADABLE)


def transient_throttle(result: str, reason: str) -> bool:
    """True when a `throttled` verdict is worth hitting again soon.

    `throttled` covers situations that behave nothing alike. A 403/429/999
    limiter, or an upstream API outage, may well clear in seconds. An anti-bot
    challenge, a 5xx, or a body too short to read will not: they persist for as
    long as the site is in that state, and hammering a challenge deepens the
    block we are already under.

    A DENYLIST, not an allowlist of retryable reasons: every throttle that
    predates the three named above behaved as transient, and an allowlist
    silently reclassified them — the Indeed jobData outage among them, which is
    as transient as a rate limit. Only the three verdicts that introduced
    persistent throttling opt out.

    Both consumers need the distinction. The scrape-time screen uses it to decide
    whether to re-fetch within the run (retrying the persistent kind tripled the
    burst into the very limiter RECHECK_BUDGET exists to cap). The tracker
    re-check uses it to decide whether to leave the role's last-checked timestamp
    unset — which puts it at the FRONT of the next run's stalest-first queue.
    Right for something that may clear; ruinous for something that will not,
    because that role then never leaves the front and, once enough accumulate,
    they consume the whole per-run budget and nothing else is re-checked again."""
    return result == "throttled" and not any(m in reason for m in _PERSISTENT_THROTTLES)


_APPLY = [
    re.compile(r"\bapply\b", re.I),
    re.compile(r"\bsolicitar\b", re.I),
    re.compile(r"\bbewerben\b", re.I),
    re.compile(r"\bpostuler\b", re.I),
    re.compile(r"submit application", re.I),
    re.compile(r"easy apply", re.I),
    re.compile(r"start application", re.I),
    re.compile(r"ich bewerbe mich", re.I),
]

_MIN_CONTENT_CHARS = 300


# ── Description extraction ──────────────────────────────────────────────────

# Job descriptions get inlined into the LLM system prompt; an 8 KB ceiling
# keeps prompt size predictable without truncating realistic JDs.
_MAX_DESCRIPTION_CHARS = 8000

# Site-specific JD containers, tried before falling back to body extraction.
# Each pattern finds the opening tag of the description block, and the block
# runs to its own </div> (`_div_inner`), past the blocks inside it. A pattern reads
# that tag alone — `[^<>]`, and a lookahead nothing backtracks into — so the
# page is read in linear time (see `_HARD_EXPIRED`): the `<div[^>]*…(.*?)</div>`
# these replaced rescanned the rest of the page from every unclosed opening tag.
# The one difference in what they find: a `<` inside a tag, which well-formed
# HTML escapes, now ends the tag rather than being read as part of it — here,
# in the script/style and body tags below, and in `_HTML_TAG_RE`.
_SITE_DESCRIPTION_TAGS = [
    # LinkedIn guest job page — `show-more-less-html__markup` wraps the JD.
    re.compile(r'<div(?=[^<>]*?class="[^"<>]*?show-more-less-html__markup)[^<>]*>', re.I),
    # Indeed full-page JD container.
    re.compile(r'<div(?=[^<>]*?id="jobDescriptionText")[^<>]*>', re.I),
    # Glassdoor JD container.
    re.compile(r'<div(?=[^<>]*?class="[^"<>]*?jobDescriptionContent)[^<>]*>', re.I),
]
# A <div> opening or closing, its name alone read: a `<` in an attribute must
# not hide an opening tag, or the block would end one </div> early. Group 1
# takes part in a closing one.
_DIV_TAG_RE = re.compile(r"<(/)?div(?=[\s/>])", re.I)
_BODY_OPEN_RE = re.compile(r"<body[^<>]*>", re.I)
_BODY_CLOSE_RE = re.compile(r"</body>", re.I)

# The elements whose text is never the description, by the names still sought
# (`_strip_script_style`). The two-name pattern says which it found by whether
# group 1 took part, because under re.I `script` also matches `ſcrıpt`.
_SCRIPT_STYLE_OPEN_RE = {
    ("script", "style"): re.compile(r"<(?:(script)|style)[^<>]*>", re.I),
    ("script",): re.compile(r"<script[^<>]*>", re.I),
    ("style",): re.compile(r"<style[^<>]*>", re.I),
}
_SCRIPT_STYLE_CLOSE_RE = {
    "script": re.compile(r"</script>", re.I),
    "style": re.compile(r"</style>", re.I),
}
# A tag runs from a `<` to the next `>` with no `<` between: read as
# `<[^>]+>`, a page of `<` and no `>` was scanned to its end from every one.
_HTML_TAG_RE = re.compile(r"<[^<>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
# Tags that do not end a line of text; a comment counts, since React leaves one
# between the pieces of a sentence.
_INLINE_TAG_RE = re.compile(
    r"<(?:/?(?:a|abbr|b|em|font|i|mark|small|span|strong|sub|sup|u)\b|!--)", re.I)

# A LinkedIn page's own signals. The banner is LinkedIn's markup, which a
# description cannot carry. The top card, banner and apply control included,
# comes before the description.
_LINKEDIN_CLOSED_RE = re.compile(r'<[^<>]*?class="[^"<>]*?closed-job__flavor--closed', re.I)
_LINKEDIN_APPLY_RE = re.compile(r"public_jobs_apply-link-onsite|job-details-topcard-apply-modal")
_LINKEDIN_DESCRIPTION_RE = re.compile(
    r'<(?:div|section)(?=[^<>]*?class="[^"<>]*?(?:description__text|show-more-less-html))', re.I)

# Matches the numeric job ID in a LinkedIn /jobs/view/ URL. Handles both the
# bare-ID form (/jobs/view/4419521927) and the slug form
# (/jobs/view/software-engineer-at-acme-4419521927). The non-greedy prefix
# lets any slug be consumed before the trailing ID is captured. ASCII digits
# only, as for currentJobId below: `\d` takes any script's, and the guest
# endpoint answers 404 for such an id, which reads as a closed posting.
_LINKEDIN_VIEW_RE = re.compile(
    r"linkedin\.com/jobs/view/(?:[^?#/]*?)([0-9]+)(?:[/?#]|$)", re.IGNORECASE
)
# Two more spellings of one job, read on a linkedin.com host only: the
# /comm/jobs/view/<id> a job-alert email links to, and the currentJobId=<id> a
# search or collection page carries in the address bar.
_LINKEDIN_COMM_PATH_RE = re.compile(r"/comm(/jobs/view/[^?#]*)", re.IGNORECASE)
_ASCII_DIGITS_RE = re.compile(r"[0-9]+")


def linkedin_guest_jd_url(url: str) -> str | None:
    """Map a LinkedIn URL that names a job to the public guest job-posting API
    endpoint, which returns the full JD HTML without authentication.

    The regular /jobs/view/ page is login-walled when fetched from a
    datacenter IP — it inconsistently returns a sign-in preview that passes
    the liveness check but carries no extractable JD. The guest endpoint
    (jobs-guest/jobs/api/jobPosting/{id}) returns the complete JD reliably and
    is the same mechanism JobSpy uses for linkedin_fetch_description. Returns
    None for non-LinkedIn or unparseable URLs so callers fall back to the
    original URL.

    A scraped URL is always /jobs/view/<id>. A link a person pastes (the UI's
    Add-Job) may be one of two other spellings of the same job — a job-alert
    email's /comm/jobs/view/<id>, or a search page's currentJobId=<id> — and
    fetched as pasted, each read LinkedIn's sign-in page, long enough to pass
    for a description. Those two are host-checked, so another site's
    `currentJobId` never names a LinkedIn job."""
    m = _LINKEDIN_VIEW_RE.search(url or "")
    if m:
        return _linkedin_guest(m.group(1))
    if not _on_linkedin(url):
        return None
    parts = urlsplit(url)
    comm = _LINKEDIN_COMM_PATH_RE.fullmatch(parts.path)
    if comm:
        m = _LINKEDIN_VIEW_RE.search("linkedin.com" + comm.group(1))
        return _linkedin_guest(m.group(1)) if m else None
    job_id = (parse_qs(parts.query).get("currentJobId") or [""])[0]
    return _linkedin_guest(job_id) if _ASCII_DIGITS_RE.fullmatch(job_id) else None


def _on_linkedin(url: str) -> bool:
    try:
        host = (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return False
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def _linkedin_guest(job_id: str) -> str:
    return f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"


# Every job key is interpolated into the jobData GraphQL query string, so this
# charset gate doubles as the injection guard.
_INDEED_JK_CHARSET = re.compile(r"[0-9A-Za-z]+")


def indeed_job_key(url: str | None) -> str | None:
    """The Indeed job key — the first top-level `jk` query param — from a URL
    on any *.indeed.com host (viewjob, m./country subdomains, rc/clk tracking
    redirects), or None if this isn't an Indeed posting URL.

    Parsed with urllib rather than a regex scan: a scan can be hijacked by a
    jk= embedded in another param's VALUE (e.g. a redirect target), and a wrong
    key comes back absent from jobData — which reads as "removed" and would
    discard a live role. Host-checked so a jk-shaped param on another site (or
    a lookalike domain) never counts.

    The key — not the page — is Indeed's liveness handle: the posting page is
    Cloudflare-walled to a plain fetch, but the jobData GraphQL API answers by
    job key with a definitive `expired` flag. See fetch_indeed_expiry."""
    try:
        parts = urlparse(url or "")
        host = parts.hostname or ""
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if host != "indeed.com" and not host.endswith(".indeed.com"):
        return None
    vals = parse_qs(parts.query).get("jk")
    key = vals[0] if vals else None
    return key if key and _INDEED_JK_CHARSET.fullmatch(key) else None


def _indeed_key(url: str) -> str | None:
    """The Indeed job key in `url`: its `jk`, else the `vjk` a search page uses
    for the job it has open, read under indeed_job_key's own host and charset
    rules."""
    jk = indeed_job_key(url)
    if jk:
        return jk
    try:
        p = urlsplit(url)
    except ValueError:
        return None
    vjk = parse_qs(p.query).get("vjk")
    if not vjk:
        return None
    return indeed_job_key(urlunsplit((p.scheme, p.netloc, p.path, urlencode({"jk": vjk[0]}), "")))


def board_posting_key(url: str | None) -> str | None:
    """The job board's own key for the posting a link names, however the link
    is spelled: a LinkedIn job by the guest URL its id builds
    (linkedin_guest_jd_url says which links name one), an Indeed job as
    `indeed:<jk>`, from its `jk` or the `vjk` a search page uses for the job it
    has open. None for a link that names no LinkedIn or Indeed job.

    A key, not a link: a trailing slash, LinkedIn's `trackingId`/`refId` or
    Indeed's `&from=serp&vjs=3` on a link a person pasted leave it unchanged,
    so the pasted link and the canonical one the scraper writes read as the
    one posting they are. The two boards the scraper searches, so every row
    the daily writes has one; and unlike a careers page, which several
    openings of one employer can share, it names exactly one posting."""
    url = (url or "").strip()
    guest = linkedin_guest_jd_url(url)
    if guest:
        return guest
    jk = _indeed_key(url)
    return f"indeed:{jk}" if jk else None


# A fragment that can carry a job id. Fragment-routed career sites keep it
# there — BrassRing's `…/Home?partnerid=…#jobDetails=1474445_5313`, Bullhorn's
# `https://jobs.<agency>.com/#/jobs/12345` — so dropping every fragment read
# two of their jobs as one, and refused the second as already on the board
# with no way past it. A fragment with none of these is an in-page anchor
# (`#app`, `#top`) and is dropped; one with a digit is kept even when it is a
# numbered anchor (`#section-2`). The asymmetry is the point: keeping one
# fragment too many costs a second evaluation, dropping one too many hides a job.
# A text-fragment directive (`#:~:text=…`, which Chrome and Google add to a link
# copied from a highlight) is never part of a site's routing, so it is cut off
# before the fragment is judged (_TEXT_DIRECTIVE).
_POSTING_FRAGMENT_RE = re.compile(r"[/=\d]")
_TEXT_DIRECTIVE = ":~:"


@functools.lru_cache(maxsize=1 << 15)      # a description is found by the key of every queued link
def posting_key(url: str | None) -> str:
    """One key per posting however its link is spelled: its board's key
    (board_posting_key), else the URL without case in its host, a trailing
    slash, a text-fragment directive or a fragment with no `/`, `=` or digit
    in it (_POSTING_FRAGMENT_RE says why). Add-Job's "already on your board"
    check and the tracker's placement of a status (pipeline/app/data.py) both
    read a posting through it, so the two cannot disagree on which links are
    one posting."""
    url = (url or "").strip()
    board = board_posting_key(url)
    if board:
        return board
    try:
        p = urlsplit(url)
    except ValueError:
        return url
    fragment = p.fragment.split(_TEXT_DIRECTIVE, 1)[0]
    fragment = fragment if _POSTING_FRAGMENT_RE.search(fragment) else ""
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, fragment))


def is_liveness_verifiable(url: str | None) -> bool:
    """Whether a posting URL has a working unauthenticated liveness path.

    That's LinkedIn URLs naming a job (mappable to the guest JD endpoint,
    `linkedin_guest_jd_url`) and
    Indeed URLs carrying a `jk` job key (checkable via the jobData GraphQL API —
    the Cloudflare wall only guards the website, not the API the scraper already
    uses). Glassdoor still serves a JS / anti-bot interstitial to a plain HTTP
    fetch — no JD, no apply control, no closed-marker — so liveness can't be
    determined and the re-check skips it rather than burning a fetch on a page
    it can't classify. An Indeed URL is verifiable, but this process can check
    it only when `indeed_liveness_available()`; the re-check counts the rest
    rather than fetching them.

    The re-check fetches every URL this admits at a host the code builds —
    www.linkedin.com's guest endpoint or apis.indeed.com — never the URL's own,
    which is why a hosted board runs it without net_guard
    (tests/test_screen.py holds that, for the URL shapes in its corpus: a
    posting link of every board handoff tags, so a new site's URLs are there
    to be admitted — one outside it adds its own). A site added here that
    fetches the posting's own URL would make the re-check fetch a host a
    person chose, and must then pass `public_only` on a hosted board, as
    Add-Job does."""
    return linkedin_guest_jd_url(url) is not None or indeed_job_key(url) is not None


def indeed_liveness_available() -> bool:
    """Whether this process can check an Indeed posting: fetch_indeed_expiry
    takes the jobData API's headers from jobspy, which a hosted board never
    installs (it never scrapes), and posts with requests. Answered by
    find_spec on the top-level names, so nothing is imported to ask — jobspy
    pulls in pandas. The one answer the re-check (what it skips) and
    features (what the page says) both read."""
    for name in ("jobspy", "requests"):
        try:
            if importlib.util.find_spec(name) is None:
                return False
        except (ImportError, ValueError):
            return False
    return True


def _strip_script_style(s: str) -> str:
    """`s` with each <script> and <style> element replaced by a space, from
    its opening tag to the first closing tag of its name after it.

    Read forward once. An opening tag nothing closes is left in place (its
    tag is stripped later, its text kept, as before), and so is every later
    one of that name, since nothing closes those either — where
    `<(script|style)[^>]*>.*?</\\1>` searched to the end of the page again from
    each of them."""
    out = []
    kept = at = 0
    names = ("script", "style")
    while names:
        m = _SCRIPT_STYLE_OPEN_RE[names].search(s, at)
        if m is None:
            break
        if len(names) == 1:
            name = names[0]
        else:
            name = "script" if m.group(1) is not None else "style"
        close = _SCRIPT_STYLE_CLOSE_RE[name].search(s, m.end())
        if close is None:
            names = tuple(n for n in names if n != name)
            at = m.end()
            continue
        out += (s[kept:m.start()], " ")
        kept = at = close.end()
    out.append(s[kept:])
    return "".join(out)


def _clean_html(s: str) -> str:
    """Strip scripts/styles + all HTML tags, decode entities, collapse whitespace."""
    s = _strip_script_style(s)
    s = _HTML_TAG_RE.sub(" ", s)
    s = html.unescape(s)
    return _WHITESPACE_RE.sub(" ", s).strip()


def _page_lines(page: str) -> str:
    """The text a person sees on `page`, a line per block element: no scripts,
    styles or attributes, each run of spaces one space."""
    s = _WHITESPACE_RE.sub(" ", _strip_script_style(page))
    s = _HTML_TAG_RE.sub(lambda m: "" if _INLINE_TAG_RE.match(m[0]) else "\n", s)
    return "\n".join(" ".join(line.split()) for line in html.unescape(s).split("\n"))


def _closed_on(said: str):
    """(the words, where they end) for each "closed on <date>" in `said` that
    says what closed."""
    for m in _CLOSED_ON_RE.finditer(said):
        before = said[max(0, m.start() - _NAMES_POSTING_MAX):m.start()].rpartition("\n")[2]
        named = _NAMES_POSTING_RE.search(before)
        if named or not before:
            yield (named[0] if named else "") + m[0], m.end()


def _stated_closure(page: str) -> str | None:
    """The words with which `page` says its posting is closed, or None. Every
    match is tried, since a page can carry the wording in its copy and a real
    notice as well."""
    # A condition reads as a question, which states nothing: before the wording
    # ("once the job is closed") it takes the wording with it, and after it
    # ("this job is closed once filled") _LIMITED_RE sees the "?". A closure
    # "until" some day is still one, so that ends the sentence instead.
    said = _CONDITION_RE.sub(
        lambda m: "." if m[0].lower().startswith(("until", "till")) else "?", _page_lines(page))
    stated = ((m[0], m.end()) for pat in _HARD_EXPIRED for m in pat.finditer(said))
    for words, end in itertools.chain(stated, _closed_on(said)):
        if not _LIMITED_RE.match(said, end):
            return words[-80:]
    return None


def _element_inner(page: str, open_re, close_re) -> str | None:
    """What lies between the first tag `open_re` finds in `page` and the
    first `close_re` after it — or None when there is no such tag, or nothing
    after it closes it, in which case nothing closes a later one either, so
    none is tried. Two searches, each reading forward once."""
    m = open_re.search(page)
    if m is None:
        return None
    close = close_re.search(page, m.end())
    return None if close is None else page[m.end():close.start()]


def _div_inner(page: str, open_re) -> str | None:
    """What lies between the first <div> `open_re` finds in `page` and the
    </div> that closes it, the ones inside it counted: a description is often
    built of blocks, and the first </div> ended it at "About us" (#326). When
    nothing closes it, the rest of the page, since losing a requirement is
    worse than keeping a footer. None when there is no such <div>."""
    m = open_re.search(page)
    if m is None:
        return None
    depth = 1
    for tag in _DIV_TAG_RE.finditer(page, m.end()):
        depth += -1 if tag.group(1) else 1
        if not depth:
            return page[m.end():tag.start()]
    return page[m.end():]


def extract_description(html_body: str) -> str:
    """Pull the visible job description text from a fetched page.

    Tries site-specific selectors (LinkedIn, Indeed, Glassdoor) first because
    they isolate the actual JD from page chrome. Falls back to the whole
    `<body>` so unknown sites still produce *something* usable."""
    if not html_body:
        return ""
    # First, so that a <div> written in a script is not counted as a block.
    html_body = _strip_script_style(html_body)
    for open_tag in _SITE_DESCRIPTION_TAGS:
        inner = _div_inner(html_body, open_tag)
        if inner is not None:
            cleaned = _clean_html(inner)
            if cleaned:
                return cleaned[:_MAX_DESCRIPTION_CHARS]
    body = _element_inner(html_body, _BODY_OPEN_RE, _BODY_CLOSE_RE)
    if body is not None:
        return _clean_html(body)[:_MAX_DESCRIPTION_CHARS]
    return _clean_html(html_body)[:_MAX_DESCRIPTION_CHARS]


# ── Liveness check ──────────────────────────────────────────────────────────

def classify_liveness(status: int, final_url: str, body: str) -> tuple[str, str]:
    """Return (result, reason): result is 'active', 'expired', 'throttled', or
    'uncertain'. `throttled` is a rate-limit/sign-in wall we couldn't read —
    distinct from a confirmed-gone `expired` and from a transient `uncertain`.

    **`expired` requires positive evidence.** Only a signal that says the posting
    is GONE may produce it — a 404/410, an error redirect, a closure banner, or a
    listing page we landed on instead of the posting. Everything else, including
    a body too short to read, resolves to a non-fatal verdict.

    That asymmetry is the whole design, because the two errors do not cost the
    same: a wrong `throttled` costs one re-fetch next run, while a wrong
    `expired` writes `screened-dead` into scan-history and deletes a live job
    from every future run, permanently. This module is a hand port of career-ops'
    liveness-core.mjs and it drifts every release — 5xx, 200-served bot walls and
    upstream's `redirected_off_posting` were all the SAME failure reaching the
    same fallthrough. Requiring positive evidence retires that whole class
    instead of naming its members one at a time, so the next thing upstream
    learns about costs us a re-fetch rather than a role.

    The bound on holding is the scraper: a held URL never enters scan-history, so
    it is re-checked only while the search still returns it — a genuinely dead
    posting drops out of the results on its own."""
    if status in (404, 410):
        return "expired", f"HTTP {status}"
    # Status-based throttle decision comes BEFORE any body/URL inspection: a
    # 403/429/999 wall carries the same apply chrome a live JD does, so trusting
    # the body here would misread a wall as active (or its emptiness as expired).
    if status in _THROTTLE_STATUSES:
        return "throttled", f"HTTP {status} (rate-limited / sign-in wall)"
    if status >= _SERVER_ERROR_MIN:
        return "throttled", f"HTTP {status} ({_R_SERVER_ERROR} — not a removed posting)"
    if _EXPIRED_URL.search(final_url):
        return "expired", f"error redirect: {final_url}"
    page, closed = body, None
    if not _on_linkedin(final_url):
        closed = _stated_closure(body)
    else:
        # LinkedIn says a job is closed in its own banner, above the
        # description, and drops its apply control, so what an employer wrote
        # is never read as LinkedIn saying it. Should it rename the banner, the
        # wording there still counts. Beside an apply control neither does, as
        # in career-ops: that is a page we do not know, and the row is kept.
        page = _LINKEDIN_DESCRIPTION_RE.split(body, maxsplit=1)[0]
        if not _LINKEDIN_APPLY_RE.search(body):
            closed = ("LinkedIn's closed banner" if _LINKEDIN_CLOSED_RE.search(body)
                      else _stated_closure(page))
    if closed:
        return "expired", f"body: {closed}"
    if any(p.search(body) for p in _APPLY):
        return "active", "apply control visible"
    # No apply control. Before reading that absence as "gone", rule out a
    # 200-served anti-bot wall — its body is the challenge, not the posting.
    for pat in _BOT_CHALLENGE:
        if pat.search(body):
            return "throttled", f"{_R_BOT_CHALLENGE}: {pat.pattern}"
    for pat in _LISTING_PAGE:
        if pat.search(page):
            return "expired", f"listing page: {pat.pattern}"
    # Too short to be a posting AND no apply control — we did not read a page we
    # can judge. That is not evidence of removal: it is equally an unrecognised
    # challenge, a JS-rendered shell, or a truncated response. Hold and re-check.
    if len(body.strip()) < _MIN_CONTENT_CHARS:
        return "throttled", f"{_R_UNREADABLE} (unreadable, not confirmed gone)"
    return "uncertain", "content present, no apply control"


_MAX_REDIRECTS = 5


def fetch_and_classify(url: str, timeout: int = 8, *,
                       public_only: bool = False) -> tuple[str, str, str]:
    """Fetch the page and return (liveness_result, reason, html_body).

    The body is returned so the caller can also mine it for the job
    description without paying for a second HTTP request.

    `public_only` is for a URL a person hands a server that shares its network
    with services they must not read (hosted owner mode's Add-Job): the fetch
    goes through `net_guard.guarded_session` and every redirect is followed by
    hand, so `net_guard.check_url` sees each Location before it is requested.
    A refusal raises `net_guard.BlockedURL` rather than folding into
    "uncertain", because the caller owes the person its sentence, and an
    "uncertain" would read as a posting we could not judge and send the
    evaluation on blind. It is also bounded, in time and in size, where the
    unguarded fetch is not (see `_PUBLIC_FETCH_SECONDS`). Without it the fetch
    is exactly what it always was: the screen stage and the local UI may read
    any address, loopback included."""
    import requests  # transitive dep via python-jobspy

    if public_only:
        return _fetch_public(url, timeout)
    try:
        session = requests.Session()
        session.max_redirects = _MAX_REDIRECTS
        resp = session.get(
            url, headers={"User-Agent": _UA}, timeout=timeout, allow_redirects=True
        )
        final_scheme = urlparse(str(resp.url)).scheme.lower()
        if final_scheme not in ("http", "https"):
            return "uncertain", f"unexpected scheme after redirect: {final_scheme}", ""
        result, reason = classify_liveness(resp.status_code, str(resp.url), resp.text)
        return result, reason, resp.text
    except Exception as exc:
        return "uncertain", f"request error: {exc}", ""


# The guarded fetch's bounds. It runs on a server other services share, so a
# page that is hostile, broken or a tarpit must not decide how long it runs,
# nor how much of the memory it takes. requests' `timeout` limits each socket
# read, not the fetch, so a server sending a byte at a time never trips it; the
# whole chain therefore gets one deadline. Hosted owner mode's Add-Job does not
# wait that long: it gives the fetch its own, shorter deadline
# (server._JD_FETCH_DEADLINE), then frees the board's evaluation slot, tells the
# owner the page was too slow and abandons the thread — so this deadline does
# not decide what the owner sees. It is what then ends that abandoned thread's
# fetch and its connections, rather than leaving them for the far end to close.
# No deadline can end the CPU work on the page — classifying it here, and
# pulling the description out of it on Add-Job's own thread — so that work is
# bounded by the cap below only because every pattern it runs takes time linear
# in the page (see `_HARD_EXPIRED`): Python's `re` holds the GIL for the whole
# of one search, and a pattern quadratic on some page froze the whole process,
# the board's event loop included, for hours past every deadline here.
#
# The body is read in pieces up to a cap measured AFTER decompression, because a
# few hundred bytes of nested gzip unpack to gigabytes. A job posting is far
# below the cap (a LinkedIn guest page is ~100 KB, a heavy career site 1-2 MB);
# a page cut there is judged on what was read. No stage of the read — the
# socket, or any decoder — hands on more than _PUBLIC_WORK_FACTOR times the cap,
# which is what ends a stream that decodes to nothing: compressed text is a
# fraction of its size, so a real page never comes near that at any stage.
_PUBLIC_FETCH_SECONDS = 60
_MAX_PUBLIC_BODY_BYTES = 5 * 1024 * 1024
_PUBLIC_READ_CHUNK = 64 * 1024
_PUBLIC_WORK_FACTOR = 4

# The content-codings the guarded fetch asks for, and unpacks itself rather
# than leaving it to urllib3, whose decoders are not bounded the way the cap
# needs: its `deflate` decoder buffers every byte it is given until its first
# attempt produces output, so a zlib header followed by endless empty blocks
# grew without limit inside a single read, where neither the cap nor the clock
# could look; and whether one read's output is bounded at all depends on the
# release. Asked for by name, because requests' default adds `br` and `zstd`
# whenever their modules happen to be installed. A coding the guard does not
# know is passed over, as urllib3 passes one over, so a page mislabelled
# `Content-Encoding: utf-8` still reads. More than five in one header is
# refused, urllib3's own limit (`MultiDecoder.max_decode_links`), since each
# holds a decoder's state.
_PUBLIC_ACCEPT_ENCODING = "gzip, deflate"
_PUBLIC_CODINGS = {"gzip": "gzip", "x-gzip": "gzip", "deflate": "deflate"}
_MAX_PUBLIC_CODINGS = 5


def _too_slow() -> str:
    return f"the page took longer than {_PUBLIC_FETCH_SECONDS:g} seconds to load"


def _fetch_public(url: str, timeout: int) -> tuple[str, str, str]:
    """`fetch_and_classify(..., public_only=True)`: the guarded chain, run on
    a worker thread that the caller waits on until the deadline and no longer.

    The chain watches the clock itself between hops and between reads, but
    some waits are out of its reach — connecting to each of the many addresses
    a name may resolve to, or a TLS handshake or response headers sent a byte
    at a time — so the deadline is the caller's too. Past it the session is
    aborted, which shuts down every connection the worker opened so that it
    ends rather than lingers, and the caller gets "uncertain" on time."""
    session = net_guard.guarded_session()
    deadline = time.monotonic() + _PUBLIC_FETCH_SECONDS
    outcome = {}

    def work():
        try:
            outcome["value"] = _fetch_public_chain(session, url, timeout, deadline)
        except BaseException as exc:  # handed to the caller, which raises it
            outcome["error"] = exc
        finally:
            session.close()

    worker = threading.Thread(target=work, name="guarded-fetch", daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        session.abort()
        return "uncertain", f"request error: {_too_slow()}", ""
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def _fetch_public_chain(session, url: str, timeout: int,
                        deadline: float) -> tuple[str, str, str]:
    import requests

    try:
        current = url
        # One request per hop, and as many hops as the unguarded path's
        # max_redirects allows, so both give up on the same chain with the
        # same "Exceeded N redirects." reason.
        for _ in range(_MAX_REDIRECTS + 1):
            net_guard.check_url(current)
            left = deadline - time.monotonic()
            if left <= 0:
                raise requests.Timeout(_too_slow())
            # Streamed, so nothing is read before we ask: a redirect's body is
            # never read at all (the guarded session does not pre-read it).
            resp = session.get(
                current,
                headers={"User-Agent": _UA, "Accept-Encoding": _PUBLIC_ACCEPT_ENCODING},
                timeout=min(timeout, left), allow_redirects=False, stream=True,
            )
            try:
                location = session.get_redirect_target(resp)
                if location is None:
                    body = _read_capped(resp, deadline)
                    result, reason = classify_liveness(resp.status_code, str(resp.url), body)
                    return result, reason, body
                current = urljoin(str(resp.url), location)
            finally:
                # Close the connection rather than pool it: a body left unread
                # (a redirect's, or the rest past the cap) must not be what
                # the next request on it reads.
                resp.raw.close()
                resp.close()
        raise requests.TooManyRedirects(f"Exceeded {_MAX_REDIRECTS} redirects.")
    except net_guard.BlockedURL:
        raise
    except Exception as exc:
        blocked = _blocked_cause(exc)
        if blocked is not None:
            raise blocked from None
        return "uncertain", f"request error: {exc}", ""


def _read_capped(resp, deadline: float) -> str:
    """A streamed response's body as text, at most _MAX_PUBLIC_BODY_BYTES of
    it after decompression, given up at `deadline`.

    The bytes come off the socket as sent (`read1(decode_content=False)`, one
    socket read per call, so the clock is looked at between a slow server's
    bytes) and are unpacked here, one `_Inflate` per content-coding, each
    asked for no more than the reader still wants — so the cap holds before
    the memory is spent rather than after, and every stage is bounded by
    `_PUBLIC_WORK_FACTOR` and looks at the clock however little its input
    unpacks to. None of that rests on how the installed urllib3 decodes;
    `TestFetchPublicIsBounded` measures it. The text is decoded by requests'
    own `.text`, so a guarded body reads exactly as an unguarded one does."""
    cap = _MAX_PUBLIC_BODY_BYTES
    limit = _PUBLIC_WORK_FACTOR * cap
    source = _SocketBody(resp.raw, deadline, limit)
    for coding in _content_codings(resp.headers.get("Content-Encoding", "")):
        source = _Inflate(source, coding, deadline, limit)
    buf = bytearray()
    while len(buf) < cap:
        chunk = source.read(min(_PUBLIC_READ_CHUNK, cap - len(buf)))
        if not chunk:
            break
        buf += chunk
    resp._content = bytes(buf)
    return resp.text


def _check_deadline(deadline: float) -> None:
    if time.monotonic() > deadline:
        import requests
        raise requests.Timeout(_too_slow())


def _undecodable(detail: str):
    import requests
    return requests.exceptions.ContentDecodingError(detail)


def _content_codings(header: str) -> list:
    """The codings in a Content-Encoding header that the guard undoes, in the
    order they must be undone — the last one applied first, as RFC 9110 lists
    them in the order they were applied. `identity` and a coding the guard
    does not know are passed over (see `_PUBLIC_ACCEPT_ENCODING`); a header
    naming more than _MAX_PUBLIC_CODINGS raises."""
    names = [name.strip().lower() for name in header.split(",")]
    names = [name for name in names if name]
    if len(names) > _MAX_PUBLIC_CODINGS:
        raise _undecodable(f"the page is compressed {len(names)} times over")
    return [_PUBLIC_CODINGS[name] for name in reversed(names) if name in _PUBLIC_CODINGS]


class _SocketBody:
    """The body as it came off the wire, one socket read per `read`, at most
    `limit` bytes in all; the clock is looked at before each read."""

    def __init__(self, raw, deadline: float, limit: int):
        self._raw = raw
        self._deadline = deadline
        self._left = limit

    def read(self, n: int) -> bytes:
        if self._left <= 0:
            return b""
        _check_deadline(self._deadline)
        data = self._raw.read1(min(n, self._left), decode_content=False) or b""
        self._left -= len(data)
        return data


def _zlib_wrapped(head: bytes) -> bool:
    """Whether a `deflate` body opens with the zlib wrapper the coding is
    defined as (RFC 9110), rather than the bare deflate stream some servers
    send under the same name. urllib3 tells them apart by trying the first and
    falling back — which is the buffer that had no limit. Two bytes settle it
    instead: a bare stream can only look wrapped if it opens with a stored
    block whose padding bits are not zero, and encoders write zeros."""
    cmf, flg = head[0], head[1]
    return cmf & 0x0F == 8 and cmf >> 4 <= 7 and (cmf << 8 | flg) % 31 == 0


class _Inflate:
    """One gzip or deflate coding undone, pulled from: `read(n)` returns at
    most `n` bytes, b"" once the stream is over, and hands on at most `limit`
    bytes in all.

    Each zlib call is asked for no more than `n` (`max_length`), so what it
    holds back is input not yet consumed (`unconsumed_tail`) or, when it
    filled its output, output it has not handed over yet — which is why a full
    call is followed by another before more input is read, however empty the
    tail. Its input is one read from the stage below, so nothing here grows
    past that. A stream that ends early (a truncated body) ends with what it
    decoded, and gzip members after the first are read as other clients read
    them — trailing bytes that are not one are ignored — as urllib3 does."""

    def __init__(self, source, coding: str, deadline: float, limit: int):
        self._source = source
        self._coding = coding
        self._deadline = deadline
        self._left = limit
        self._z = None
        self._head = b""      # deflate: the first byte, until a second says which form
        self._tail = b""      # input the decoder has not consumed
        self._full = False    # the last call filled its output; more may be held back
        self._later_member = False
        self._over = False

    def _start(self, data: bytes) -> bytes:
        if self._coding == "gzip":
            self._z = zlib.decompressobj(16 + zlib.MAX_WBITS)
            return data
        head = self._head + data
        if len(head) < 2:
            self._head = head
            return b""
        self._head = b""
        self._z = zlib.decompressobj(zlib.MAX_WBITS if _zlib_wrapped(head) else -zlib.MAX_WBITS)
        return head

    def read(self, n: int) -> bytes:
        while not self._over and self._left > 0:
            _check_deadline(self._deadline)
            if self._tail or self._full:
                data, self._tail = self._tail, b""
            else:
                data = self._source.read(_PUBLIC_READ_CHUNK)
                if not data:
                    break
            if self._z is None:
                data = self._start(data)
                if self._z is None:
                    continue
            want = max(1, min(n, self._left))
            try:
                out = self._z.decompress(data, want)
            except zlib.error:
                if self._later_member:
                    break
                raise _undecodable(
                    f"the page is marked {self._coding}-compressed but could not be unpacked"
                ) from None
            self._full = len(out) >= want
            self._tail = self._z.unconsumed_tail
            if self._z.eof:
                self._full = False
                if self._coding != "gzip":
                    self._over = True
                else:
                    # Another member may follow (`cat a.gz b.gz` is one valid body).
                    self._tail = self._z.unused_data
                    self._z = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    self._later_member = True
            if out:
                self._left -= len(out)
                return out
        self._over = True
        return b""


def _blocked_cause(exc: BaseException):
    """The BlockedURL somewhere behind `exc`, if any. urllib3 and requests let
    it through unwrapped today; a release that starts wrapping connect errors
    must not turn the guard's refusal into an "uncertain" the person never
    hears the reason for."""
    seen = set()
    stack = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, net_guard.BlockedURL):
            return cur
        linked = (cur.__cause__, cur.__context__, getattr(cur, "reason", None), *cur.args)
        stack.extend(x for x in linked if isinstance(x, BaseException))
    return None


def check_liveness(url: str, timeout: int = 8) -> tuple[str, str]:
    """Back-compat wrapper that returns just (result, reason). Existing tests
    and external callers use this; the description-backfill path calls
    `fetch_and_classify` directly to also receive the page body."""
    result, reason, _ = fetch_and_classify(url, timeout)
    return result, reason


def classify_each(items, url_of, *, timeout: int = 8, max_workers: int = 8):
    """Fetch + classify each item's URL in parallel, yielding (item, result,
    reason, body) as each completes.

    `url_of(item)` returns the item's posting URL. LinkedIn /jobs/view/ URLs are
    fetched through the guest endpoint (the regular page is login-walled from
    datacenter IPs); the CSV/tracker URL is never mutated, only the fetch target.
    An item with no URL yields ('uncertain', '', ''); a fetch that raises is
    caught and yields ('uncertain', 'fetch error: ...', '') so one bad URL can't
    abort the whole sweep. Shared by the scrape-time screen and the tracker
    liveness re-check (pipeline/recheck.py) so the parallel-fetch + guest-mapping
    mechanics live in exactly one place."""
    def _one(item):
        url = (url_of(item) or "").strip()
        if not url:
            return item, "uncertain", "", ""
        fetch_url = linkedin_guest_jd_url(url) or url
        try:
            # Retry a `throttled` result (transient rate-limit) with linear
            # backoff; a raised error is NOT retried (it's an immediate
            # uncertain) and a conclusive result returns at once.
            for attempt in range(_THROTTLE_RETRIES + 1):
                result, reason, body = fetch_and_classify(fetch_url, timeout)
                retryable = transient_throttle(result, reason)
                if not retryable or attempt == _THROTTLE_RETRIES:
                    return item, result, reason, body
                time.sleep(_THROTTLE_BACKOFF * (attempt + 1))
        except Exception as exc:
            return item, "uncertain", f"fetch error: {exc}", ""

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_one, it) for it in items]
        for fut in as_completed(futures):
            yield fut.result()


# ── Indeed liveness via the jobData GraphQL API ──────────────────────────────

_INDEED_GRAPHQL_URL = "https://apis.indeed.com/graphql"

# Keys per jobData request. 25 keeps each query small; a full multi-hundred-role
# backlog is still only a handful of requests (less traffic than one scrape pass).
_INDEED_BATCH_SIZE = 25


def _jobdata_query(keys, fields: str) -> str:
    """The jobData GraphQL query for a batch of job keys, asking each job for
    `fields` alone."""
    joined = ", ".join(f'"{k}"' for k in keys)
    return ("query GetJobData { jobData(input: {jobKeys: [" + joined + "]}) "
            "{ results { job { " + fields + " } } } }")


def _fetch_jobdata(keys, fields: str, *, timeout: int) -> list[dict]:
    """One batched jobData lookup on Indeed's GraphQL API: the jobs it returned.

    Same endpoint + embedded mobile-app credentials the JobSpy scraper uses.
    The headers come from jobspy so the credentials can't drift; the endpoint
    URL and the jobData query are OURS (jobspy only ships a jobSearch query),
    so a jobspy upgrade won't fix them if Indeed ever moves the API. Indeed's
    Cloudflare wall guards the website, not this API, so it works where a page
    fetch can't — including datacenter IPs. A job key the API no longer knows
    is silently OMITTED from the results; absence semantics belong to the
    caller (classify_indeed_each treats absence-from-a-non-empty-batch as
    removed).

    Raises RuntimeError on ANY transport- or shape-level failure (HTTP error,
    GraphQL errors, malformed/non-JSON payload) so the classifier has exactly
    one failure signal to map to `throttled` — a broken read must never look
    like a verdict."""
    import requests  # transitive dep via python-jobspy
    from jobspy.indeed.constant import api_headers

    headers = api_headers.copy()
    # jobspy threads this header per search country, but jobData KEY lookups are
    # country-agnostic — probed identical results (same keys, same expired
    # flags) under US/DE/GB — so a constant is safe even for country-subdomain
    # keys (de.indeed.com, …) the verifiability gate admits.
    headers["indeed-co"] = "US"
    resp = requests.post(
        _INDEED_GRAPHQL_URL, headers=headers, json={"query": _jobdata_query(keys, fields)},
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"jobData HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"jobData non-JSON response: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("jobData response is not a JSON object")
    if payload.get("errors"):
        first = (payload["errors"][0] or {}).get("message", "unknown")
        raise RuntimeError(f"jobData GraphQL error: {first}")
    results = ((payload.get("data") or {}).get("jobData") or {}).get("results")
    if results is None:
        raise RuntimeError("jobData response missing data.jobData.results")
    return [(res or {}).get("job") or {} for res in results]


def fetch_indeed_expiry(keys, *, timeout: int = 8) -> dict[str, bool]:
    """{jk: expired} for each job the jobData API returned (_fetch_jobdata, whose
    failures it raises). Liveness needs none of the description, so it is not
    asked for."""
    return {job["key"]: bool(job.get("expired"))
            for job in _fetch_jobdata(keys, "key expired", timeout=timeout)
            if job.get("key") is not None}


def fetch_indeed_description(url: str, *, timeout: int = 8) -> str:
    """A live Indeed posting's description, from the jobData API, in the
    Markdown JobSpy gives the evaluator. "" for a link that names no Indeed job
    and for a posting that has expired or is gone. Raises like _fetch_jobdata,
    ImportError included where jobspy is not installed (a hosted board).

    The request goes to Indeed's API and never to the link's own host, so it
    needs no net_guard."""
    key = _indeed_key(url)
    if not key:
        return ""
    from jobspy.util import markdown_converter
    for job in _fetch_jobdata([key], "key expired description { html }", timeout=timeout):
        if job.get("key") == key and not job.get("expired"):
            return markdown_converter((job.get("description") or {}).get("html") or "")
    return ""


def fetch_indeed_employer_links(urls, *, timeout: int = 15) -> dict[str, str]:
    """{link: employer's own link} for the Indeed links whose posting gives one.
    Indeed's own form is no employer's link. Raises like _fetch_jobdata."""
    by_key = {key: url for url in urls if (key := _indeed_key(url))}
    keys, out = list(by_key), {}
    for i in range(0, len(keys), _INDEED_BATCH_SIZE):
        for job in _fetch_jobdata(keys[i:i + _INDEED_BATCH_SIZE],
                                  "key recruit { viewJobUrl }", timeout=timeout):
            link = str((job.get("recruit") or {}).get("viewJobUrl") or "")
            if job.get("key") in by_key and link.startswith("http") and not _indeed_key(link):
                out[by_key[job["key"]]] = link
    return out


def classify_indeed_each(items, key_of, *, timeout: int = 8,
                         chunk_size: int = _INDEED_BATCH_SIZE):
    """Classify each item's Indeed posting via batched jobData lookups, yielding
    (item, result, reason, body) — the same shape classify_each yields, so the
    tracker re-check consumes both transports with one accounting loop. `body`
    is always '' (there is no page to mine on this path).

    Verdicts: a returned expired=False is `active`; expired=True is `expired`;
    a key ABSENT from a batch that returned others is `expired` too (the API
    silently omits keys it no longer knows — verified with a bogus-key probe);
    absent from an EMPTY batch is `uncertain` (indistinguishable from a silently
    rejected query, and uncertain never discards). A failed batch yields
    `throttled` for that chunk only — no read happened, so the re-check leaves
    those roles unstamped and retries them next run; later chunks still run.
    ImportError is the exception: a missing dependency is permanent for this
    process, so it propagates instead of posing as a retryable throttle.
    There's no in-call retry (unlike the LinkedIn throttle backoff): a batch
    failure is batch-wide, and the re-check's staleness state IS the retry
    mechanism. Items whose key_of() is falsy yield `uncertain` unqueried."""
    keyed = []   # (item, key) pairs — the key is computed once, not per phase
    for item in items:
        key = key_of(item)
        if key:
            keyed.append((item, key))
        else:
            yield item, "uncertain", "no Indeed job key", ""
    step = max(1, chunk_size)
    for i in range(0, len(keyed), step):
        chunk = keyed[i:i + step]
        try:
            expiry = fetch_indeed_expiry([key for _, key in chunk], timeout=timeout)
        except ImportError:
            # jobspy/requests absent (e.g. a UI-only venv): permanent, so a
            # `throttled` verdict would re-queue the backlog forever behind a
            # "will retry" that never can. Surface the real failure.
            raise
        except Exception as exc:
            for item, _ in chunk:
                yield item, "throttled", f"jobData request failed: {exc}", ""
            continue
        for item, key in chunk:
            if key in expiry:
                if expiry[key]:
                    yield item, "expired", "marked expired on Indeed", ""
                else:
                    yield item, "active", "listed live on Indeed", ""
            elif expiry:
                yield item, "expired", "removed from Indeed (absent from jobData)", ""
            else:
                yield item, "uncertain", "empty jobData response", ""


def classify_liveness_each(items, url_of, *, timeout: int = 8, max_workers: int = 8):
    """Site-routed liveness classification, yielding (item, result, reason,
    body) for every item: Indeed postings (a jk-bearing URL) go through the
    batched jobData API (their pages are Cloudflare-walled to a plain fetch),
    everything else through the per-URL page fetch. Callers never partition by
    site themselves; the routing lives here, beside is_liveness_verifiable, and
    the two must agree — a new verifiable site means extending BOTH the gate
    and this dispatch. `max_workers` paces only the page-fetch pool; the Indeed
    batches are already few (~items/25 requests). An Indeed item needs
    `indeed_liveness_available()`: without it classify_indeed_each raises
    ImportError, so a caller leaves those items out (recheck._select does)."""
    # One materializing pass: url_of/indeed_job_key run once per item, and a
    # one-shot iterable (generator) is safe — a second scan of `items` would
    # find it exhausted and silently drop whichever partition is built second.
    tagged = [(it, indeed_job_key(url_of(it))) for it in items]
    fetched = [it for it, key in tagged if not key]
    indeed = [it for it, key in tagged if key]
    yield from classify_each(fetched, url_of, timeout=timeout, max_workers=max_workers)
    yield from classify_indeed_each(
        indeed, lambda it: indeed_job_key(url_of(it)), timeout=timeout)


# ── Main entry point ────────────────────────────────────────────────────────

def run(config_path: Path, career_ops_path: Path | None = None) -> int:
    """Screen filtered_jobs.csv in-place.

    Returns the number of rows dropped: liveness failures plus the rows the
    remote-consistency guard dropped (below), off-site and ineligible alike.

    If `career_ops_path` is provided, the run also:
      1. Loads URLs already known (scan-history.tsv + pipeline.md + applications.md)
         and drops them *before* any HTTP fetches. With 100-result scrapes
         on a daily cadence ~80% of rows are repeats — skipping them here is
         the biggest cost saving in the pipeline.
      2. Records URLs that fail the liveness check back to scan-history.tsv
         with status `screened-dead`, so future runs skip them too instead of
         re-fetching a guaranteed-dead URL each day.
      3. Records the rows the remote-consistency guard dropped as
         `screened-offsite` — see below — so the same far-away posting is not
         re-fetched every morning either.

    After the description backfill this stage re-runs filter's remote-
    consistency guard (pipeline.remote_signal) over the rows it keeps. Filter
    could only judge rows that arrived with a JD; LinkedIn's arrive empty and
    are backfilled here, so this is the first time most of them can be judged.
    A row the JD says is on-site has `is_remote` rewritten to False; one that a
    remote pass alone returned, and that is not local to one of the user's
    non-remote passes, is dropped. The one it turns on-site and keeps then
    meets filter's location checks (`negative_locations`, `eligible_locations`
    — remote_signal.location_eligible), because it passed filter through the
    remote bypass with no JD to judge and never met them; a row they refuse is
    dropped and recorded like an off-site one, since it is the same far-away
    posting seen through the user's own lists rather than their passes.
    `filter.remote_requires_mention: false` disables it. A remote JD that
    restricts residency to one state is not this guard's problem (it mentions
    remote, so it passes).
    """
    import yaml
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")

    with open(config_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    scfg = cfg.get("screen") or {}

    liveness_on = bool(scfg.get("liveness", False))
    liveness_timeout = int(scfg.get("liveness_timeout", 8))
    remote_guard = remote_signal.guard_enabled(cfg)
    local_locations = remote_signal.local_pass_locations(cfg) if remote_guard else []
    # The location half of filter.is_eligible, for the rows the guard turns
    # on-site below; compiled the way filter compiles them, from the same keys.
    fcfg = cfg.get("filter") or {}
    negative_loc_pattern = remote_signal.compile_alternation(fcfg.get("negative_locations"))
    eligible_loc_pattern = remote_signal.compile_alternation(fcfg.get("eligible_locations"))

    if not liveness_on:
        print("[screen] liveness disabled -- skipping (set screen.liveness: true to enable)")
        return 0

    # One guard where there were two: read_rows reads missing, zero-byte and
    # header-only alike as "no rows", which is the only distinction this stage
    # ever drew between them.
    jobs = read_rows(FILTERED_PATH)
    if not jobs:
        # Converge the file on the one shape a producer writes. A header-only
        # filtered_jobs.csv — left by a pre-rowio run, or by a tool that wrote a
        # header — reads as no rows here but is not zero bytes on disk, so
        # without this it stays that way through every later --skip-filter run
        # and the invariant is permanently violated in the one place it matters.
        # Nothing is created if the file is simply absent.
        if FILTERED_PATH.exists() and FILTERED_PATH.stat().st_size:
            write_rows(FILTERED_PATH, [])
        print("[screen] no rows in filtered_jobs.csv -- nothing to screen")
        return 0

    # A filter run on a minimal CSV may have no `description` column at all,
    # and the backfill below sets the key on some rows only. Normalizing it onto
    # every row here means write_rows' own default — the first row's keys — is
    # already the right column set, so there is no fieldnames local to thread
    # through the eighty lines between the read and the write.
    for job in jobs:
        job.setdefault("description", "")

    # Early dedup against scan-history / pipeline / applications — these URLs
    # have been seen before, so an HTTP fetch and description extract would be
    # wasted work that bridge would discard anyway.
    skipped_seen = 0
    if career_ops_path is not None and career_ops_path.exists():
        # Local import to avoid a top-level cycle if bridge ever pulls from screen.
        from pipeline.bridge import append_easy_apply_urls, is_easy_apply_row, load_seen_urls
        # Record easy-apply URLs from the FULL set, before the dedup drop below.
        # An already-tracked SmartApply role is removed here as a repeat and never
        # reaches bridge, so this is the only stage that can persist its flag for
        # the UI's apply-button gating.
        # append_easy_apply_urls strips/dedups/skips blanks itself.
        append_easy_apply_urls(
            career_ops_path,
            [j.get("job_url") for j in jobs if is_easy_apply_row(j)],
        )
        seen_urls = load_seen_urls(career_ops_path)
        if seen_urls:
            before = len(jobs)
            jobs = [j for j in jobs if (j.get("job_url") or "").strip() not in seen_urls]
            skipped_seen = before - len(jobs)
            if skipped_seen:
                print(f"[screen] skipping {skipped_seen} already-seen URL(s)")

    if not jobs:
        # Everything was already seen. Truncated, not header-only: a header is
        # not zero bytes, so bridge's "did upstream produce anything" test saw a
        # file with content and went looking for rows that were never there.
        #
        # Kept as its own exit rather than falling through to the identical
        # write at the end (`kept` would also be empty): the count in this
        # message is the one a reader wants when a whole run is a repeat, and
        # the tail's "kept 0, dropped 0 of 0 new" does not carry it.
        write_rows(FILTERED_PATH, [])
        print(f"[screen] all {skipped_seen} job(s) already seen — nothing new to screen")
        return 0

    kept: list[dict] = []
    dead_entries: list[dict] = []
    offsite_entries: list[dict] = []
    offsite_rows: list[dict] = []
    dropped = 0
    held = 0
    offsite = 0
    ineligible = 0
    backfilled = 0

    # classify_liveness_each routes by site and yields as results land: Indeed
    # postings go through the batched jobData API, everything else through the
    # parallel page fetch (LinkedIn -> guest endpoint). The same helper drives
    # the tracker liveness re-check (pipeline/recheck.py).
    #
    # This calls the ROUTER, not classify_each underneath it. Calling the page
    # fetch directly is what made Indeed contribute zero evaluated rows: its
    # posting pages answer an unauthenticated fetch with a 401 bot-detection
    # interstitial, whose body trips the anti-bot check, so every Indeed row
    # resolved `throttled` and was held. Held rows never enter scan-history, so
    # they were re-found and re-held every run — permanently invisible, while
    # the jobData API reported those same keys live. Indeed outscores LinkedIn
    # at this point in the chain (its rows arrive with descriptions, where
    # LinkedIn's arrive empty and are backfilled here), so the silent loss was
    # the larger half of the funnel.
    #
    # A career-ops Map job is on its employer's own site, which this page fetch
    # mostly cannot read, so career-ops reads it (career_ops_map.classify_each).
    from pipeline import career_ops_map      # it imports _batch_common, which imports this
    from_map = [j for j in jobs if career_ops_map.is_map_row(j)]
    from_boards = [j for j in jobs if not career_ops_map.is_map_row(j)]
    for job, result, reason, body in itertools.chain(
        classify_liveness_each(
            from_boards, lambda j: j.get("job_url") or "", timeout=liveness_timeout),
        career_ops_map.classify_each(from_map, career_ops_path),
    ):
        title = (job.get("title") or "?")[:60]
        if result == "expired":
            dropped += 1
            print(f"  SKIP {title} -- liveness: {reason}")
            url = (job.get("job_url") or "").strip()
            if url:
                dead_entries.append({
                    "url": url,
                    "title": (job.get("title") or "").strip(),
                    "company": (job.get("company") or "").strip(),
                })
            continue
        if result == "throttled":
            # Rate-limited / sign-in wall — we couldn't actually read it. HOLD it
            # for the next run rather than finalizing on no signal: don't keep it
            # (its body is the wall, not a JD, so it'd reach evaluation with an
            # empty description) and don't record it screened-dead (it's not
            # gone). Recording neither means its URL never enters scan-history,
            # so the next scrape re-finds and re-checks it — same "retry next
            # run" stance the tracker re-check (pipeline/recheck.py) takes.
            held += 1
            print(f"  HOLD {title} -- {reason} (retry next run)")
            continue
        # Backfill missing description from the page body we already fetched
        # (throttled bodies are held above, so anything here is a real page).
        if not (job.get("description") or "").strip() and body:
            extracted = extract_description(body)
            if extracted:
                job["description"] = extracted
                backfilled += 1
        # Now that the row has whatever JD it is going to get, ask filter's
        # question again: does a posting the board flagged remote say so? And
        # the question that follows it there: a row turned on-site is one
        # filter waved through the remote bypass, so it meets the location
        # checks here for the first time. Not on a None verdict — a row the
        # guard left alone either confirmed its remote claim or already
        # passed those checks in filter as the on-site row it always was.
        verdict = remote_signal.judge_remote_row(job, local_locations) if remote_guard else None
        if verdict == remote_signal.OFFSITE or (
            verdict == remote_signal.ONSITE
            and not remote_signal.location_eligible(job, negative_loc_pattern, eligible_loc_pattern)
        ):
            if verdict == remote_signal.OFFSITE:
                offsite += 1
            else:
                ineligible += 1
                print(f"  SKIP {title} -- on-site in an ineligible location: "
                      f"{remote_signal.describe_dropped(job)}")
            offsite_rows.append(job)
            url = (job.get("job_url") or "").strip()
            if url:
                offsite_entries.append({
                    "url": url,
                    "title": (job.get("title") or "").strip(),
                    "company": (job.get("company") or "").strip(),
                })
            continue
        kept.append(job)

    # Both kinds of guard drop reach the log, the dropped-rows file and (below)
    # scan-history together: the ineligible row is the same far-away on-site
    # posting, found through the user's location lists instead of their passes.
    remote_signal.report_dropped(offsite_rows, "screen")
    if offsite_rows:
        # Extend, not overwrite: filter wrote this run's first half of the list.
        remote_signal.write_dropped(offsite_rows, "screen", extend=True)

    # `kept` is empty when every job was dropped or held, which wrote the same
    # header-only file as the all-seen exit above until write_rows made every
    # "produced nothing" exit in the chain agree on one shape.
    write_rows(FILTERED_PATH, kept)

    # Record dead URLs so we don't re-fetch them next run. Done after the pool
    # completes so we hit the TSV with a single appender, not 8 concurrent ones.
    if career_ops_path is not None and dead_entries:
        from pipeline.bridge import append_to_scan_history
        append_to_scan_history(
            career_ops_path, dead_entries, date.today().isoformat(), status="screened-dead",
        )
    # Off-site drops are recorded the same way, under their own status. The
    # pre-screen dedup above treats every scan-history status as seen —
    # load_seen keys on the URL and consults the status/date only to expire
    # `screened-offsite` lines after SCAN_HISTORY_EXPIRY days — which is what
    # stops the same far-away posting being re-fetched and re-judged every
    # morning. The trade-off: broadening the search passes later does not
    # resurrect these rows on its own until that expiry (sixty days), and a
    # user can delete the lines sooner. `screened-dead` stays permanent.
    if career_ops_path is not None and offsite_entries:
        from pipeline.bridge import append_to_scan_history
        append_to_scan_history(
            career_ops_path, offsite_entries, date.today().isoformat(),
            status="screened-offsite",
        )

    print(
        f"[screen] kept {len(kept)}, dropped {dropped} of {len(jobs)} new "
        f"(held: {held}, offsite: {offsite}, ineligible: {ineligible}, "
        f"backfilled: {backfilled}, skipped-seen: {skipped_seen})"
    )
    return dropped + offsite + ineligible


if __name__ == "__main__":
    line_buffer_stdout()

    cfg_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "config" / "search.yml"
    run(cfg_path.resolve())
