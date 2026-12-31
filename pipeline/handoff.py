"""Browser-agent handoff: turn the scored queue + JOB_LOG.md into a work-order.

The pipeline's job is to FIND roles; a browser agent (Claude Cowork, OpenClaw,
a local Agent-SDK/`claude -p` runner, ...) does the APPLYING. This module is the
seam between the two. It is deliberately agent-agnostic: it emits a plain,
self-describing work-order that any browser agent can consume, and it never
drives a browser itself.

Two moving parts:

1. A structured status tracker (``role-status.jsonl``) — one JSON line per role
   that has been acted on, keyed by ``company::role`` (board/req-id/case
   normalized away). This is the machine source of truth for "what's done".
   It is seeded once from the historical prose in ``JOB_LOG.md`` and, going
   forward, the browser agent appends structured lines (or a work-order
   writeback) so we never again depend on parsing prose.

2. A work-order per job site (``next-roles-<board>.jsonl`` + ``.md``) — the scored
   queue minus everything already in the tracker, partitioned by the site each
   posting URL belongs to and ranked best-first within each site, every row
   carrying an empty ``status`` column the agent writes back. One session per
   site lets the agent log into each site once and work its roles, then move on.
   The tracker (1) is shared across all sessions.
   One tracked status is NOT subtracted: ``ready-to-submit`` (the form is filled
   and the agent stopped before Submit, per the submit policy) comes back at the
   TOP of its site's session, status pre-filled, until the person records
   ``applied`` — see build_work_order and SUBMIT_POLICIES. And a ``claimed``
   entry is forgotten once it goes stale (HANDOFF_CLAIM_TTL_HOURS), so a
   crashed session's roles come back as fresh rows — see _expire_stale_claims.

`reconcile()` builds (1) from JOB_LOG.md; `build_sessions()` builds (2) (over
`build_work_order()`, which produces the single deduped/ranked list). `run()`
wires them together as a re-runnable stage (orchestrate calls it directly);
`main()` is its argparse wrapper for `python -m pipeline.handoff`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import threading
from dataclasses import asdict, dataclass, replace
from datetime import date as _date, datetime, timedelta, timezone
from pathlib import Path

import yaml

from pipeline import never_apply, state_sync
from pipeline._batch_common import (
    APPLY_MIN_SCORE, EVIDENCE_HEADINGS, STANDING_ANSWERS_HEADING, atomic_write_text, env_float,
    env_int, has_non_latin_letter, identity_key as _name_key, name_form, normalize_company,
    notes_urls, read_text,
)
from pipeline.app import data as _data
from pipeline.remote_signal import _LOG_LIMIT
from pipeline.resume_text import upload_resume_path
from pipeline.screen import board_posting_key
from pipeline.work_location import OUT_OF_AREA_TAG, commutable_area
from pipeline.tracker_layout import SEPARATOR_RE, career_ops_dir, split_row
from pipeline.stdio import line_buffer_stdout

ROOT = Path(__file__).resolve().parent.parent

# ── File-name conventions (shared by CLI + tests so they can't drift) ──────────
# The work-order is split into one session per site: next-roles-<board>.jsonl
# / .md (see work_order_paths). WORK_ORDER_JSONL is the LEGACY combined name —
# still read on writeback (an agent may be finishing a pre-upgrade file) and used
# as the "both"/generic fallback, but run() no longer writes it.
DEFAULT_TRACKER_NAME = "role-status.jsonl"
# The rule role_key keyed a ledger entry by, written beside it ("keyed"). 2 is
# _batch_common.identity_key's: a name with a non-Latin letter keyed in full.
# An entry without it was keyed by an older version, from its ASCII letters and
# digits alone, and load_tracker re-keys it once (run() then names what shared
# its key). Bump it, and teach load_tracker the step, if role_key changes again.
IDENTITY_RULE = 2
WORK_ORDER_JSONL = "next-roles.jsonl"
_WORK_ORDER_GLOB = "next-roles*.jsonl"   # matches per-site files AND the legacy one
HANDOFF_README = "HANDOFF-README.md"     # seeded agent-instructions file — a distinct name so it
                                         # never collides with a README the user's folder already has
HANDOFF_PROFILE = "PROFILE.md"           # the living master the agent qualifies + tailors against and
                                         # GROWS as it learns (seeded once from career-ops; never clobbered)
HANDOFF_RESUME_RUNBOOK = "RESUME-RUNBOOK.md"   # the recipe (schema + fill target + rules) a capable
                                               # agent follows to rebuild/override a résumé from PROFILE.md


def _is_combined(board: str) -> bool:
    """True for the "all sites" selector / legacy combined build (not one site)."""
    return board in ("", "both")


def _work_order_stem(board: str) -> str:
    return "next-roles" if _is_combined(board) else f"next-roles-{board}"


def work_order_paths(out_dir, board: str) -> tuple[Path, Path]:
    """The (jsonl, md) work-order pair for one site's session:
    next-roles-<board>.jsonl / .md. ("both"/"" → the legacy combined name.)"""
    out_dir, stem = Path(out_dir), _work_order_stem(board)
    return out_dir / f"{stem}.jsonl", out_dir / f"{stem}.md"


def _board_from_filename(name: str) -> str:
    """Inverse of work_order_paths for the jsonl name: 'next-roles-indeed.jsonl'
    → 'indeed'; the legacy 'next-roles.jsonl' → 'both'."""
    stem = Path(name).stem
    prefix = "next-roles-"
    return stem[len(prefix):] if stem.startswith(prefix) else "both"


def _work_order_jsonls(out_dir, *, include_legacy: bool = True) -> list[Path]:
    """The work-order jsonl files present in out_dir, sorted. include_legacy=False
    drops the combined next-roles.jsonl, leaving only the per-site sessions."""
    paths = sorted(Path(out_dir).glob(_WORK_ORDER_GLOB))
    return paths if include_legacy else [p for p in paths if p.name != WORK_ORDER_JSONL]

# Statuses a role can carry in the tracker. Any role present in the tracker is
# "touched" and excluded from the work-order — except READY_STATUS, which is
# re-emitted at the top until the person records `applied` (build_work_order).
# (A stale `claimed` is not excluded because it is not present: run() prunes it
# from the tracker first — CLAIM_TTL_ENV.) Precedence resolves conflicts when the
# same role is seen from multiple sources (e.g. parsed as a prose skip AND
# present in the Applied table → applied wins).
# Pinned by tests/test_handoff.py::TestStatusPrecedence — renumbering is a
# behaviour change for every merge, not a cosmetic one.
READY_STATUS = "ready-to-submit"   # form filled + reviewed, stopped before Submit
STATUS_PRECEDENCE: dict[str, int] = {
    "applied": 6,      # submitted successfully
    "handoff": 5,      # blocked on something only the person can do (login, CAPTCHA, code)
    READY_STATUS: 4,   # awaiting the person's click on Submit — outranks an in-progress claim
    "drafted": 3,      # written but not sent (e.g. a Work-at-a-Startup note left for review)
    "skipped": 2,      # evaluated and passed on
    "claimed": 1,      # in progress this session — lowest because it EXPIRES (#178)
}
# A status that can expire ranks below every status that cannot. A claim that
# outranked a skip took the skip with it when it expired: the agent claims a
# role, the person's JOB_LOG records it skipped, and a day later the role was
# re-offered — then hidden again when the log was re-read.
# Writeback spellings accepted for a status that is rendered under another name.
# `ready` is the short form a person types by hand; the canonical token is the
# one WRITEBACK_STATUSES renders, so the two never coexist in the tracker.
_STATUS_ALIASES: dict[str, str] = {"ready": READY_STATUS}

# A claim EXPIRES (#178). `claimed` is written BEFORE the work — an intention,
# not an outcome — so a crashed, timed-out or Ctrl-C'd session leaves its
# claims behind, and a permanent claim subtracted the session's first (best-
# scoring) roles from every future work-order with nothing saying so. A claim
# that nothing has replaced is therefore forgotten once it is this many hours
# old (_expire_stale_claims), and its role comes back as an ordinary fresh row.
# The clock is when the claim was written (load_writeback), so a claim a session
# is still working is never re-handed while it is fresh — re-handing a live role
# risks a duplicate application, a worse failure than a crashed one returning a
# few hours late. 12h is longer than any plausible session and short enough
# that a crashed role is back the next morning. Non-positive disables expiry.
# Which claims age, and which stay, is _expire_stale_claims' docstring.
CLAIM_TTL_ENV = "HANDOFF_CLAIM_TTL_HOURS"
DEFAULT_CLAIM_TTL_HOURS = 12.0
_CLAIM_TTL_MAX_HOURS = 1e6   # ~114 years: past this a timedelta overflows, so it means "never"


def claim_ttl_hours() -> float:
    """HANDOFF_CLAIM_TTL_HOURS as a number expiry can use. Non-positive, `inf`
    or anything past _CLAIM_TTL_MAX_HOURS disables expiry (0.0) — `inf` is the
    obvious spelling of "keep claims forever", and timedelta raises on it; `nan`
    warns and falls back to the default. env_float promises not to crash, and a
    TTL that crashed the handoff build would break that promise one call later."""
    ttl = env_float(CLAIM_TTL_ENV, DEFAULT_CLAIM_TTL_HOURS)
    if math.isnan(ttl):
        print(f"[handoff] {CLAIM_TTL_ENV}={os.environ.get(CLAIM_TTL_ENV)!r} is not a number of "
              f"hours — using {DEFAULT_CLAIM_TTL_HOURS:g}")
        return DEFAULT_CLAIM_TTL_HOURS
    return 0.0 if ttl <= 0 or ttl > _CLAIM_TTL_MAX_HOURS else ttl

# ── Submit policy ──────────────────────────────────────────────────────────────
# What the browser agent does at the Submit button. The DEFAULT is the safe one:
# nothing is sent without the person seeing it. Ordered {id: gloss}; the gloss is
# one line because .env.example mirrors it verbatim in a fixed shape
# (`#   <id>   <gloss>`) that tests/test_handoff.py::TestEnvExampleSubmitPolicy
# parses back — that guard is what keeps the two from drifting. Every renderer
# that states the policy (README, work-order header, kickoff and per-role
# prompts) takes it as an explicit `policy=` kwarg and resolves the env only when
# None, so tests pass values instead of setenv.
SUBMIT_POLICY_ENV = "HANDOFF_SUBMIT_POLICY"
DEFAULT_SUBMIT_POLICY = "stop-before-submit"
SUBMIT_POLICIES: dict[str, str] = {
    "stop-before-submit": ("fill and review every application, stop before Submit and record "
                           "ready-to-submit; you click Submit and record applied"),
    "submit-all": "submit every application the agent prepares, then record applied",
}
# Older/shorter spellings accepted on read (env, UI) but never rendered.
_POLICY_ALIASES: dict[str, str] = {
    "review": "stop-before-submit",
    "all": "submit-all",
    # Submitted Indeed Apply and LinkedIn Easy Apply forms, which no agent is
    # given now (BY_HAND_BOARDS): what is left of it is the default.
    "submit-easy-apply": "stop-before-submit",
    "easy-apply": "stop-before-submit",
}
_warned_policies: set[str] = set()


def canonical_policy(value: str | None) -> str | None:
    """A policy id or alias → the canonical id; None when unknown. The UI's
    local-config save validates through this so it accepts the aliases the env
    reader accepts and writes the canonical id."""
    v = (value or "").strip().lower()
    if not v:
        return None
    v = _POLICY_ALIASES.get(v, v)
    return v if v in SUBMIT_POLICIES else None


def submit_policy(env=None) -> str:
    """The active submit policy from HANDOFF_SUBMIT_POLICY (default
    stop-before-submit). An unknown value falls back to the default with ONE
    warning line per distinct value per process — a typo must not silently turn
    into submit-all, and must not print on every render either."""
    env = os.environ if env is None else env
    raw = (env.get(SUBMIT_POLICY_ENV) or "").strip()
    if not raw:
        return DEFAULT_SUBMIT_POLICY
    policy = canonical_policy(raw)
    if policy:
        return policy
    if raw not in _warned_policies:
        _warned_policies.add(raw)
        print(f"[handoff] unknown {SUBMIT_POLICY_ENV}={raw!r} — using "
              f"{DEFAULT_SUBMIT_POLICY} (one of: {', '.join(SUBMIT_POLICIES)})")
    return DEFAULT_SUBMIT_POLICY


def _resolve_policy(policy: str | None) -> str:
    """The renderer-side half of the kwarg rule: an explicit value (id or
    alias) wins; None means the env decides. An unknown explicit value is a
    programming error, not a config one, so it raises."""
    if policy is None:
        return submit_policy()
    canonical = canonical_policy(policy)
    if canonical is None:
        raise ValueError(f"unknown submit policy {policy!r}")
    return canonical


def policy_line(policy: str | None = None) -> str:
    """The one-line statement of the active policy every agent-facing surface
    carries (README, work-order header, kickoff prompt, per-role prompt), so an
    agent reading any one of them knows whether to click Submit."""
    from pipeline import apply_mode
    policy = _resolve_policy(policy)
    checked = ", ".join(host for s in apply_mode.SYSTEMS if s.no_agent and s.name not in BY_HAND_NAMES
                        for host in s.hosts)
    return (f"Submit policy: `{policy}` — {SUBMIT_POLICIES[policy]}. Never open, fill in or submit "
            f"an application on {BY_HAND_NAMES}, whatever this says. If a form shows any sign of a bot "
            "check (a CAPTCHA, or a notice such as \"protected by reCAPTCHA\"), or Apply leads to one of "
            f"these sites ({checked}), fill in nothing and record `handoff`.")


# A row is actionable ONLY while still "Evaluated" — an allowlist, matching
# role_select._PENDING_STATUSES. A denylist here failed OPEN: it silently
# admitted "Responded" (a real CANONICAL_STATES value) and any future status,
# re-applying to a role the employer already replied to (review bug M2).
_ACTIONABLE_STATUS = "Evaluated"


@dataclass
class TrackedRole:
    """One acted-on role in the status tracker."""
    key: str
    company: str
    role: str
    status: str
    board: str = ""          # a KNOWN_BOARDS tag (linkedin/indeed/glassdoor/…), or "" if unknown
    url: str = ""
    reason: str = ""
    date: str = ""
    source: str = ""         # applied_table | waas_table | needs_thomas | to_finish | claimed | skipped_prose | writeback | tracker
    employer_url: str = ""   # where the agent worked on it, for a role found on a site in BY_HAND_BOARDS


@dataclass
class QueueRole:
    """One candidate row from evaluated-roles-by-score.jsonl."""
    num: str
    score: float
    company: str
    role: str
    url: str
    status: str = ""
    report: str = ""         # career-ops-relative eval report path; feeds tailoring
    report_num: str = ""     # the row's `[N]`, for a dead link the path alone can't resolve
    easy_apply: bool = False  # a board-hosted one-click application (parse_applications' flag)
    # "On-site Chicago, IL" when the role needs a body outside every commutable
    # pass metro (#180), "" when it does not — one field, since the label is only
    # ever set for a role the predicate demoted.
    area: str = ""
    # The evaluator decided Skip (#183): never offered as a fresh role, though a
    # form already filled for it still comes back (`build_work_order`).
    skip_decided: bool = False
    # The employer's own posting, which the agent is given in place of `url`
    # (_employer_links). `url` stays the role's identity throughout.
    employer_url: str = ""

    @property
    def board(self) -> str:
        return board_of(self.employer_url or self.url)


@dataclass
class WorkOrderItem:
    """One row in the work-order handed to the browser agent."""
    rank: int
    num: str
    score: float
    company: str
    role: str
    board: str
    url: str
    status: str = ""         # agent writes back: claimed | ready-to-submit | applied | handoff | skip:<reason>
    resume_pdf: str = ""     # optional: pre-tailored resume file (--tailor enrichment)
    report: str = ""         # career-ops-relative eval report path (proof-points for tailoring)
    report_num: str = ""     # the row's `[N]`, so the readers resolve a dead link the UI can
    easy_apply: bool = False  # board-hosted one-click application — what submit-easy-apply submits
    resume_from: str = ""    # READY_STATUS when this row is a re-emitted form the person must Submit
    area: str = ""           # "On-site Chicago, IL" — sorted below every reachable role (#180)
    employer_url: str = ""   # the link the agent is given instead of `url` (QueueRole)


# ── Normalization / keys ───────────────────────────────────────────────────────
# Trailing legal-entity suffixes dropped from company names so "Ryan, LLC",
# "Ryan LLC", and "Ryan" all collide. Applied repeatedly ("X Co Ltd" → "X").
_COMPANY_SUFFIX_RE = re.compile(
    r"[\s,.]+(?:llc|inc|incorporated|corp|corporation|ltd|limited|co|company|holdings|plc|lp|llp)\.?\s*$",
    re.IGNORECASE,
)
# A parenthetical/bracket group is req-id NOISE when it contains a digit
# ("(req R0019979)", "[210669]"); alphabetic qualifiers ("(Backend)") are real
# role scope and must survive so two distinct openings don't merge.
_BRACKET_GROUP_RE = re.compile(r"\[[^\]]*\]")
_PAREN_GROUP_RE = re.compile(r"\(([^)]*)\)")
# Trailing " - <decoration>" segments on role titles that don't change the
# role's identity: worktype tags ("- Remote", "- Remote Contract") and the
# per-city labels boards stamp on identical reposted reqs ("- Tempe, AZ, USA").
# A meaningful scope segment ("- Ads", "- NLP, ML") matches neither and stays.
_ROLE_DECOR_WORK_RE = re.compile(
    r"\s+[-–—]\s+"
    r"(?:remote|hybrid|on[- ]?site|onsite|contract|full[- ]?time|part[- ]?time|"
    r"us|usa|united states|opportunity|only)"
    r"(?:[\s/]+(?:remote|hybrid|contract|opportunity|only|us|usa|united states))*"
    r"\s*$",
    re.IGNORECASE,
)
# The city rule must be CASE-SENSITIVE with real state codes: under IGNORECASE
# a bare [A-Z]{2} matched any tech pair ("- NLP, ML", "- React, UI") and merged
# genuinely distinct roles (found in review, reproduced).
_US_STATES = (
    "AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|"
    "MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC"
)
_ROLE_DECOR_CITY_RE = re.compile(
    r"\s+[-–—]\s+[A-Za-z][\w .']*,\s*(?:" + _US_STATES + r")(?:,\s*(?:USA|United States))?\s*$"
)


def norm_company(s: str, *, older: bool = False) -> str:
    """Canonical company token: lowercased, trailing legal suffix (LLC/Inc/...)
    dropped, then squeezed to alphanumerics, so "Ryan, LLC" == "Ryan". Read in
    its `name_form` and keyed by `identity_key`; `older` keys it as a version
    before IDENTITY_RULE 2 did, for _old_role_key."""
    s = ((s or "") if older else name_form(s)).strip()
    # Trailing parenthetical qualifiers on companies ("Skill (staffing)") are
    # descriptive, not identity.
    s = re.sub(r"\s*\([^)]*\)\s*$", "", s)
    prev = None
    while prev != s:
        prev = s
        s = _COMPANY_SUFFIX_RE.sub("", s)
    return normalize_company(s) if older else _name_key(s)


def norm_role(s: str, *, older: bool = False) -> str:
    """Canonical role token: lowercased, req/ID/bracket noise and trailing
    worktype/city decorations removed, squeezed to alphanumerics, so "Full
    Stack AI Engineer [R0019979]" == "Full Stack AI Engineer" and "SWE -
    Remote" == "SWE". Level markers (II/III/Senior) are preserved — they are
    distinct roles."""
    s = ((s or "") if older else name_form(s)).strip()
    s = _BRACKET_GROUP_RE.sub(" ", s)

    def _drop_if_reqish(m: re.Match) -> str:
        return " " if any(ch.isdigit() for ch in m.group(1)) else f" {m.group(1)} "

    s = _PAREN_GROUP_RE.sub(_drop_if_reqish, s).strip()
    prev = None
    while prev != s:   # peel stacked decorations ("… - Remote - Tempe, AZ, USA")
        prev = s
        s = _ROLE_DECOR_WORK_RE.sub("", s).strip()
        s = _ROLE_DECOR_CITY_RE.sub("", s).strip()
    return normalize_company(s) if older else _name_key(s)


def role_key(company: str, role: str) -> str:
    """The dedup key: f"{norm_company}::{norm_role}". Board-, case-, and
    req-id-insensitive per RUN_BOOK's dedup rule. Each half, once peeled, is
    keyed by `_batch_common.identity_key`, the board's own key, so a name
    holding a letter from outside the Latin alphabet keys in full, in its own
    script: keyed by its ASCII letters and digits alone, every fully
    non-Latin role was "::" and every "Python 工程师" was "python", and an
    outcome recorded for one was written onto another's tracker row.
    `load_tracker` re-keys a ledger entry recorded under the older key."""
    return f"{norm_company(company)}::{norm_role(role)}"


def _names_a_role(key: str) -> bool:
    """Whether a role_key can stand for one role: both halves non-empty. A
    half is empty for a cell with no letter or digit in any script ("—",
    "?"), or one the peel empties (a company that is all parenthetical,
    "(Confidential)"), which every such cell shares, so a key with one stands
    for no role in particular."""
    company, _, role = key.partition("::")
    return bool(company and role)


def _old_role_key(company: str, role: str) -> str:
    """role_key as a version before IDENTITY_RULE 2 wrote it: each half
    squeezed to its ASCII letters and digits alone. Asked only of a ledger
    written by such a version (load_tracker's `before`), to find the roles
    that shared one of its keys (_shared_before)."""
    return f"{norm_company(company, older=True)}::{norm_role(role, older=True)}"


def _one_scope(a: frozenset[str], b: frozenset[str]) -> bool:
    """Whether two titles' qualifiers (_paren_texts) can name one role: in
    each script class — the Latin alphabet, every other — one side states
    none or both state the same. So "(Remote)" and "(リモート)", one posting's
    copy on two boards in two languages, are one role, as "(Remote)" and no
    qualifier are, while "(東京)" and "(大阪)", like "(Tokyo)" and "(Osaka)",
    are two offices. A key that read non-Latin text as nothing made every pair
    of non-Latin qualifiers one."""
    def split(texts):
        other = frozenset(t for t in texts if has_non_latin_letter(t))
        return texts - other, other
    return all(not x or not y or x == y for x, y in zip(split(a), split(b)))


def _stripped_key(company: str, role: str) -> str:
    """A secondary, fuzzier key with ALL parenthetical/bracket groups removed —
    used to match a role whose subtitle appears on only one side ("Software
    Engineer - Ads (SEM Infrastructure)" vs "Software Engineer - Ads"). Routes
    through norm_role so trailing decorations are peeled identically."""
    bare = _PAREN_GROUP_RE.sub(" ", _BRACKET_GROUP_RE.sub(" ", name_form(role)))
    return f"{norm_company(company)}::{norm_role(bare)}"


def _paren_texts(role: str) -> frozenset[str]:
    """The squeezed alphabetic parenthetical qualifiers of a role title.
    Digit-bearing groups are req-id noise and don't count as qualifiers."""
    out = set()
    for m in _PAREN_GROUP_RE.finditer(name_form(role)):
        text = m.group(1)
        if text and not any(ch.isdigit() for ch in text):
            token = _name_key(text)
            if token:
                out.add(token)
    return frozenset(out)


# A posting URL → board tag. Tags align to JobSpy's Site enum values (lowercase;
# "zip_recruiter" with an underscore) so the handoff's site vocabulary matches
# config/search.yml. The scraper's own `site` column is dropped at the bridge and
# the queue is rebuilt from applications.md (URL only), so the board is re-derived
# from the URL domain here. Substring match on a lowercased URL. Order matters
# only in that the first hit wins; the domains are disjoint in practice.
_BOARD_DOMAINS: tuple[tuple[str, str], ...] = (
    ("linkedin.com", "linkedin"),
    ("indeed.com", "indeed"),
    ("glassdoor.", "glassdoor"),          # glassdoor.com / .co.uk / .ca / ...
    ("ziprecruiter.com", "zip_recruiter"),
    ("bayt.com", "bayt"),
    ("naukri.com", "naukri"),
    ("bdjobs.com", "bdjobs"),
    ("workatastartup.com", "waas"),
)
# The catch-all: anything not recognized above (incl. Google-sourced employer/ATS
# links, which don't carry a stable job-board domain) gets its own session.
OTHER_BOARD = "other"
# Every value board_of() can emit — the site vocabulary the CLI/UI expose as
# --handoff-board choices. "both" is a selector over these, not a board itself.
KNOWN_BOARDS: frozenset[str] = frozenset(tag for _, tag in _BOARD_DOMAINS) | {OTHER_BOARD}

# Free-text synonyms for _board_from_text (JOB_LOG cells like "Indeed→ryan.wd1..").
# Kept parallel to _BOARD_DOMAINS so the URL and prose taggers agree on the vocab.
_BOARD_TEXT_SYNONYMS: tuple[tuple[str, str], ...] = (
    ("linkedin", "linkedin"),
    ("indeed", "indeed"),
    ("glassdoor", "glassdoor"),
    ("ziprecruiter", "zip_recruiter"),
    ("zip recruiter", "zip_recruiter"),
    ("zip_recruiter", "zip_recruiter"),
    ("bayt", "bayt"),
    ("naukri", "naukri"),
    ("bdjobs", "bdjobs"),
    ("workatastartup", "waas"),
    ("work at a startup", "waas"),
    ("waas", "waas"),
)

# Human labels for the per-site work-order header / kickoff prompt.
_BOARD_LABELS: dict[str, str] = {
    "linkedin": "LinkedIn", "indeed": "Indeed", "glassdoor": "Glassdoor",
    "zip_recruiter": "ZipRecruiter", "bayt": "Bayt", "naukri": "Naukri",
    "bdjobs": "BDJobs", "waas": "Work-at-a-Startup", OTHER_BOARD: "other-site",
}


def board_of(url: str) -> str:
    """Map a URL to a board tag (linkedin, indeed, glassdoor, zip_recruiter,
    bayt, naukri, bdjobs, waas); an unrecognized domain → "other"."""
    u = (url or "").lower()
    for needle, tag in _BOARD_DOMAINS:
        if needle in u:
            return tag
    return OTHER_BOARD


def _board_from_text(text: str) -> str:
    """Best-effort board tag from a free-text cell like "Indeed→ryan.wd1...".
    Empty string when nothing matches (unknown, not "other")."""
    t = (text or "").lower()
    for needle, tag in _BOARD_TEXT_SYNONYMS:
        if needle in t:
            return tag
    return ""


# Sites no agent is ever given a role on: the person applies there themselves,
# from the apply kit. Both forbid automating it, and neither makes an exception
# for a form a person then submits (read 2026-12-27). LinkedIn's User Agreement,
# 8.2: "Use bots or other unauthorized automated methods to access the
# Services". Indeed's Terms, A.3.5: "Use of any automation, scripting, or bots
# to automate the Indeed Apply process outside of Indeed's official vendors and
# tooling is prohibited."
BY_HAND_BOARDS = ("linkedin", "indeed")
BY_HAND_NAMES = "LinkedIn or Indeed"
_USE_THE_KIT = "yours to send: 📋 Apply kit has the résumé, the letter and your answers to copy."
BY_HAND = ("LinkedIn and Indeed don't allow an application to be filled in by an agent, so this one "
           f"is {_USE_THE_KIT}")
NO_EMPLOYER_LINK = ("An agent can be given the employer's own posting instead, if building this role's kit or "
                    "a work-order finds one whose form is not known to check for bots.")
EMPLOYER_LOOKUPS = 25                    # how many roles one build looks up, best first
_FOUND_AS_RE = re.compile(r"(linkedin):([0-9]+)|(indeed):([0-9A-Za-z]+)")


def by_hand(url: str) -> str:
    """Why only the person may apply to this posting, as a sentence, or "": it is on
    LinkedIn or Indeed (BY_HAND_BOARDS), or on a hiring system that bans automation or
    checks for bots (apply_mode's `no_agent`). An agent can't see a hidden check, so it
    can't be trusted to stop at one."""
    if board_of(url) in BY_HAND_BOARDS:
        return BY_HAND
    from pipeline import apply_mode
    system = apply_mode.system_of(url)
    return f"No agent is sent to {system.name}, because {system.why}. This one is {_USE_THE_KIT}" if (
        system and system.no_agent) else ""


def _written_before(path: Path) -> bool:
    """Whether a work-order still holds a role that only the person may apply to, since
    it was written before that was the rule."""
    return _board_from_filename(path.name) in BY_HAND_BOARDS or any(
        by_hand(str(row.get("url") or "")) for row in _iter_jsonl(path))


def _take_out_by_hand(path: Path) -> None:
    """Such a work-order without those roles, for a build of another site, which leaves
    the rest of this one as it is. Their statuses are in the ledger by now."""
    rows, was = list(_iter_jsonl(path)), path.stat()
    theirs = [url for r in rows if by_hand(url := str(r.get("url") or ""))]
    atomic_write_text(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows
                                    if str(r.get("url") or "") not in theirs))
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))        # what a claim in it is dated by
    md = path.with_suffix(".md")
    if md.exists():
        ends = tuple(f"| {url} |" for url in theirs)
        atomic_write_text(md, "\n".join(line for line in md.read_text(encoding="utf-8").split("\n")
                                        if not line.endswith(ends)))


def _found_as(url: str) -> str:
    """The posting a role was found as, for a row whose link is the employer's:
    its board's id and not a link, since the agent may not open it there."""
    key = board_posting_key(url) or ""
    return key if key.startswith("indeed:") else f"linkedin:{key.rsplit('/', 1)[1]}" if key else ""


def _found_url(found_as) -> str:
    """The posting `_found_as` names, as a link; "" for anything else."""
    m = _FOUND_AS_RE.fullmatch(str(found_as or "").strip())
    if not m:
        return ""
    return (f"https://www.linkedin.com/jobs/view/{m[2]}" if m[1]
            else f"https://www.indeed.com/viewjob?jk={m[4]}")


def _board_label(board: str) -> str:
    return _BOARD_LABELS.get(board, board)


def _site_prefix(board: str) -> str:
    """A trailing-spaced human label for a per-site session header/prompt
    ('LinkedIn ', 'Indeed ', …); '' for the combined/legacy build."""
    return "" if _is_combined(board) else f"{_board_label(board)} "


# ── Parsing JOB_LOG.md (historical backfill) ───────────────────────────────────
# The log is written with em/en dashes between company and role. Some copies of
# the file circulate with UTF-8-as-cp1252 mojibake; normalize the common forms
# before parsing rather than failing silently on them.
_MOJIBAKE = {"â€”": "—", "â€“": "–", "â€œ": '"', "â€\x9d": '"', "â€˜": "'", "â€™": "'"}
_DASH_SEP_RE = re.compile(r"\s+[—–]\s+")
_BOLD_PAIR_RE = re.compile(r"^\s*[-*]\s+\*\*(.+?)\*\*\s*(.*)$")
_KEYWORD_LINE_RE = re.compile(
    r"^\s*-\s+(?:APPLY\s*/\s*)?(SKIPPED|DROPPED|SUBMITTED|HANDOFF|BLOCKED|CLAIMED)\b[A-Z/ ]*\s+(.*)$"
)
_KEYWORD_STATUS = {
    "SUBMITTED": "applied",
    "SKIPPED": "skipped",
    "DROPPED": "skipped",
    "HANDOFF": "handoff",
    "BLOCKED": "handoff",
    "CLAIMED": "claimed",
}
_DATE_RE = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")
_REASON_CAP = 200
# Explicit skip verdicts inside a bold-pair bullet's trailing text. Lets us
# catch the (very common) session-run bullets that end "…Skip — reason." even
# though their section heading isn't skip-titled. Verdict words only — a bullet
# that merely describes a role (e.g. "worth a retry") stays untracked.
_SKIP_VERDICT_RE = re.compile(
    r"(?i)(?<![a-z])skip(?:ped|ping)?\b|expired on indeed|no longer accepting|"
    r"listing (?:closed|removed)|(?<![a-z])moot\b"
)


def _normalize_log_text(text: str) -> str:
    for bad, good in _MOJIBAKE.items():
        text = text.replace(bad, good)
    return text


def _split_pair(text: str) -> tuple[str, str] | None:
    """Split "Company — Role" on the first em/en dash separator. Returns None
    when there is no dash pair — precision-first, we never guess."""
    parts = _DASH_SEP_RE.split(text, maxsplit=1)
    if len(parts) != 2:
        return None
    company, role = parts[0].strip(), parts[1].strip()
    if not company or not role:
        return None
    return company, role


def _truncate_role(role: str) -> str:
    """Cut trailing annotation off a prose role: " [Indeed] 2026-06-30 (...)"."""
    cut = re.split(r"\s+\[|\s+\(|:|\s+20\d\d-\d\d-\d\d", role, maxsplit=1)[0]
    return cut.strip().strip("*~").strip()


def _clean_reason(text: str) -> str:
    reason = text.strip().strip(":—–- ").strip()
    reason = reason.lstrip("(").rstrip(")").strip()
    return reason[:_REASON_CAP]


def parse_job_log(text: str, known_companies: set[str] | None = None) -> list[TrackedRole]:
    """Extract every acted-on role from JOB_LOG.md.

    High-confidence structured sources (exact): the ``## Applied`` table, the
    Work-at-a-Startup table, the ``## Needs Thomas`` / ``## To finish manually``
    bullet lists (→ handoff), and ``## Claimed``.

    Best-effort prose source (precision-first, partial recall by design): skip
    decisions written as ``**Company — Role**`` bold pairs inside ``/skip/i``
    headed sections, or on lines explicitly marked ``SKIPPED``/``DROPPED``. A
    missed skip simply reappears in a later work-order and gets re-skipped
    (cheap); we never invent a skip for a company only mentioned in passing.
    ``known_companies`` (normalized), when provided, further constrains prose
    skips to companies actually present in the queue.
    """
    text = _normalize_log_text(text or "")
    tracked: list[TrackedRole] = []

    def emit(company: str, role: str, status: str, *, board: str = "", url: str = "",
             reason: str = "", date: str = "", source: str = "") -> None:
        company, role = company.strip().strip("*~").strip(), role.strip().strip("*~").strip()
        if not company or not role:
            return
        if status == "skipped" and known_companies is not None:
            if norm_company(company) not in known_companies:
                return
        key = role_key(company, role)
        if not _names_a_role(key):
            return
        tracked.append(TrackedRole(
            key=key, company=company, role=role, status=status, board=board,
            url=url, reason=_clean_reason(reason), date=date, source=source,
        ))

    h2 = ""
    h3 = ""
    for line in text.splitlines():
        if line.startswith("## ") and not line.startswith("###"):
            h2, h3 = line[3:].strip().lower(), ""
            continue
        if line.startswith("### "):
            h3 = line[4:].strip().lower()
            continue

        in_skip_section = "skip" in h2 or "skip" in h3
        stripped = line.strip()

        # ── Markdown table rows ────────────────────────────────────────────
        if stripped.startswith("|") and not SEPARATOR_RE.match(stripped):
            cols = split_row(stripped)
            if len(cols) >= 3 and cols[1].lower() != "company":
                date = _DATE_RE.search(cols[0] or "")
                date_str = date.group(1) if date else ""
                if h2.startswith("applied") and len(cols) >= 5:
                    # | Date | Company | Role | Location/Comp | Board | Method |
                    emit(cols[1], cols[2], "applied",
                         board=_board_from_text(cols[4]), date=date_str,
                         source="applied_table")
                elif "work at a startup" in h2:
                    # | Date | Company | Role | Location | Job ID | Note |
                    note = cols[5] if len(cols) >= 6 else ""
                    status = "applied" if "SUBMITTED" in note.upper() else "drafted"
                    emit(cols[1], cols[2], status, board="waas", date=date_str,
                         reason=note if status == "drafted" else "",
                         source="waas_table")
            continue

        # ── Bulleted lines ─────────────────────────────────────────────────
        if not stripped.startswith(("-", "*")):
            continue

        # A struck-through bullet is a RESOLVED item (its outcome lives
        # elsewhere, e.g. the Applied table) — never emit it from here.
        if re.match(r"^\s*[-*]\s+~~", line):
            continue

        date_m = _DATE_RE.search(stripped)
        date_str = date_m.group(1) if date_m else ""

        keyword = _KEYWORD_LINE_RE.match(line)
        if keyword:
            status = _KEYWORD_STATUS[keyword.group(1)]
            rest = keyword.group(2).replace("**", "").strip()
            pair = _split_pair(rest)
            if pair:
                company, role = pair
                emit(company, _truncate_role(role), status,
                     board=_board_from_text(stripped), date=date_str,
                     reason=rest[len(company):] if status == "skipped" else "",
                     source="skipped_prose" if status == "skipped" else "log_line")
            continue

        bold = _BOLD_PAIR_RE.match(line)
        if not bold:
            continue
        pair = _split_pair(bold.group(1))
        if not pair:
            continue
        company, role = pair
        trailing = bold.group(2)

        # No _truncate_role here: the bold markers already bound the role
        # exactly, and its " (" cut would strip real qualifiers ("(Backend)") —
        # which the fuzzy matcher then over-matches against the sibling role
        # (review bug, reproduced). Truncation is for keyword lines only, where
        # the role runs into trailing "[board] date (commentary)" annotations.
        if h2.startswith("needs thomas"):
            emit(company, role, "handoff", reason=trailing,
                 board=_board_from_text(stripped), date=date_str, source="needs_thomas")
        elif h2.startswith("to finish manually"):
            emit(company, role, "handoff", reason=trailing,
                 board=_board_from_text(stripped), date=date_str, source="to_finish")
        elif h2.startswith("claimed"):
            emit(company, role, "claimed", board=_board_from_text(stripped),
                 date=date_str, source="claimed")
        elif in_skip_section or _SKIP_VERDICT_RE.search(trailing):
            emit(company, role, "skipped", reason=trailing,
                 board=_board_from_text(stripped), date=date_str, source="skipped_prose")

    return merge_tracked(tracked)


# ── Queue + tracker IO ─────────────────────────────────────────────────────────
def _iter_jsonl(path: Path):
    """Yield parsed objects from a jsonl file, tolerating blank/garbled lines."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    # "\n" alone: JSON escapes it inside a string, while splitlines() also
    # breaks at U+2028 and the like, which the writers here put in a name raw.
    for line in raw.split("\n"):
        line = line.strip().strip("\x00")
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            yield obj


def load_queue(path: Path) -> list[QueueRole]:
    """Read evaluated-roles-by-score.jsonl (tolerant of blank/garbled lines).

    `area` (#180) and `skip_decided` (#183) are taken from the row when the
    export carries them — the second through `_truthy`, so a quoted "false" is
    not a Skip. Nothing in this repo produces this file, and an export written
    without those keys gets no out-of-area demotion and no Skip exclusion — the
    tracker path derives both from each row's Notes, this one cannot, and
    inventing a lookup back into the tracker would make the optional artifact
    depend on the thing it exists to replace."""
    out: list[QueueRole] = []
    for o in _iter_jsonl(path):
        try:
            score = float(o.get("score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        out.append(QueueRole(
            num=str(o.get("num") or ""),
            score=score,
            company=str(o.get("company") or "").strip(),
            role=str(o.get("role") or "").strip(),
            url=str(o.get("url") or "").strip(),
            status=str(o.get("status") or "").strip(),
            # An out-of-band export has no Notes cell to derive this from, so it
            # is read straight off the object when the exporter supplied it. A
            # jsonl without the key gets no demotion — said in the docstring
            # rather than guessed at, since the alternative is re-deriving a
            # tracker fact from a file that is not the tracker.
            area=str(o.get("area") or "").strip(),
            report=str(o.get("report") or "").strip(),
            report_num=str(o.get("report_num") or "").strip(),
            easy_apply=_truthy(o.get("easy_apply")),
            skip_decided=_truthy(o.get("skip_decided")),
        ))
    return out


def _truthy(v) -> bool:
    """A jsonl/tracker flag as a bool — tolerates the string spellings an
    out-of-band export may carry ("true"/"True"/"1") without treating the
    non-empty string "false" as set."""
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("true", "1", "yes", "y")


def load_queue_from_tracker(career_ops: Path) -> list[QueueRole]:
    """Build the queue straight from career-ops' applications.md — the tracker
    every --evaluate-batch run writes. This is the default queue source when no
    scored-export jsonl exists (nothing in the repo produces one; it's an
    optional out-of-band artifact), so --handoff works on a fresh install.
    Rows without a score or URL are skipped — they aren't actionable rows.
    Statuses are the board's (state_sync.board_rows, #194): a role marked
    Applied there is out at once, pushed or not, and one moved back to
    Evaluated, or whose Skip was overruled, is in.

    An Evaluated row the evaluator decided to Skip (#183) stays in the queue,
    flagged: `skip_decided` is derived by the tracker parser from the row's own
    `Decision: Skip` mark, the same route `area` takes, so this never opens a
    report. `build_work_order` is what leaves it out, and only of the fresh
    roles, because the queue is also what decides whether a filled form comes
    back and which companies the JOB_LOG reconcile knows."""
    tracker = Path(career_ops) / "data" / "applications.md"
    if not tracker.exists():
        return []
    out: list[QueueRole] = []
    for row in state_sync.board_rows(tracker):
        score = row.get("score_value")
        url = _data.extract_url(row.get("notes", ""))
        if score is None or not url:
            continue
        # Tracker statuses are authoritative here — emit only still-Evaluated
        # rows (anything acted on, incl. Responded, is never work-order
        # material, and keeping them out makes the "N scored" summary mean the
        # real pool).
        if row.get("status_canonical") != _ACTIONABLE_STATUS:
            continue
        out.append(QueueRole(
            num=str(row.get("num") or ""),
            score=float(score),
            company=str(row.get("company") or "").strip(),
            role=str(row.get("role") or "").strip(),
            url=url,
            status=str(row.get("status_canonical") or "").strip(),
            report=str(row.get("report_path") or "").strip(),
            report_num=str(row.get("report_num") or "").strip(),
            easy_apply=_truthy(row.get("easy_apply")),
            # Derived by the tracker parser from the row's own `Work location:`
            # mark against the commutable area in effect (#180) — the same route
            # easy_apply takes, so the UI, the digest and this ranker cannot
            # come to three different answers about one role.
            area=str(row.get("area") or "").strip(),
            skip_decided=bool(row.get("skip_decided")),
        ))
    return out


def load_tracker(path: Path, *,
                 before: dict[str, list[TrackedRole]] | None = None) -> list[TrackedRole]:
    """Read role-status.jsonl (empty list if it does not exist yet).

    An entry written before IDENTITY_RULE 2 (no "keyed" beside it) was keyed
    by its names' ASCII letters and digits alone, so a fully non-Latin role
    was "::" and "Google / Java开发工程师" was "google::java", one key for
    every role that shared it: one outcome hid them all from the work-order.
    Such an entry is re-keyed, once, from the company and role it stored — the
    ones the agent wrote back, or the JOB_LOG named, for the role it acted on —
    whenever they name a role; merge_tracked then folds it into one already
    under its new key, and write_tracker stores the new key with the rule.
    `before` collects {stored key: [those entries]}, for run() to find the
    roles that shared each such key (_shared_before)."""
    out: list[TrackedRole] = []
    for o in _iter_jsonl(path):
        key = str(o.get("key") or "")
        status = str(o.get("status") or "")
        if not key or not status:
            continue
        company = str(o.get("company") or "")
        role = str(o.get("role") or "")
        stored = key
        if o.get("keyed") != IDENTITY_RULE and _names_a_role(current := role_key(company, role)):
            key = current
        out.append(TrackedRole(
            key=key,
            company=company,
            role=role,
            status=status,
            board=str(o.get("board") or ""),
            url=str(o.get("url") or ""),
            reason=str(o.get("reason") or ""),
            date=str(o.get("date") or ""),
            source=str(o.get("source") or "tracker"),
            employer_url=str(o.get("employer_url") or ""),
        ))
        if o.get("keyed") != IDENTITY_RULE and before is not None:
            before.setdefault(stored, []).append(out[-1])
    return out


def write_tracker(path: Path, roles: list[TrackedRole]) -> None:
    """Write role-status.jsonl deterministically (stable sort for clean diffs),
    each entry with the rule its key was made by (IDENTITY_RULE)."""
    lines = [
        json.dumps({**asdict(t), "keyed": IDENTITY_RULE}, ensure_ascii=False)
        for t in sorted(roles, key=lambda t: t.key)
    ]
    atomic_write_text(path, "\n".join(lines) + ("\n" if lines else ""))


def _as_utc(dt: datetime) -> datetime:
    """A naive datetime read as UTC; an aware one unchanged."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _utc_now(now: datetime | None = None) -> datetime:
    """`now` as an aware UTC datetime (the real clock when None) — the one clock
    a run stamps claims with and ages them against."""
    return _as_utc(now or datetime.now(timezone.utc))


def _claim_date(stamp: datetime) -> str:
    """The form a claim's TTL clock is stored in, and read back by _claim_stamp."""
    return stamp.isoformat(timespec="seconds")


def _claim_stamp(value: str) -> datetime | None:
    """The full timestamp a claim's `date` carries, or None when it carries
    nothing that can age. Anything unparseable is None — bridge._expired's
    "unparseable stays permanent" reading — and so, deliberately UNLIKE
    bridge._expired (which does age a bare date), is a date with no time of
    day: that is what a JOB_LOG `## Claimed` line yields, and merge_tracked
    can backfill it onto an undated writeback claim of the same role. The
    date is tried first because datetime.fromisoformat reads a bare date as
    midnight, which would age exactly those claims."""
    value = value.strip()
    try:
        _date.fromisoformat(value)
        return None
    except ValueError:
        pass
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return _as_utc(stamp)


def load_writeback(work_order_jsonl: Path, *, now: datetime | None = None,
                   ready_keys: frozenset[str] | None = None) -> list[TrackedRole]:
    """Read agent-written statuses back out of a completed next-roles.jsonl,
    so the next reconcile folds them into the tracker. A `claimed` row is
    stamped with the file's last write, or `now` if that is later: the agent
    writes the status by hand and never a time, and the file's mtime is the
    agent's last write to its own session, so it is never earlier than the
    claim. Stamping at the first READ instead made the TTL depend on how often
    `--handoff` runs: with daily runs, a claim written just after one build was
    first read a day later and hidden for two. merge_tracked keeps the
    first-seen date on every later fold (CLAIM_TTL_ENV).

    A row still holding the pre-fill a build put on it (`resume_from` and
    `status` both READY_STATUS) restates a ledger entry, which a build
    re-emits under that entry's own key. A version before IDENTITY_RULE 2 put
    it on whichever row shared the entry's older key, often another role's,
    whose form nobody filled. So where `ready_keys` (the ledger's ready
    entries) is given, such a row is not read when its key is not among them
    and its name keys differently now than it did then (_old_role_key) — the
    only rows the older build could have put another's pre-fill on. Every
    other pre-fill is read, as the work-order's own record of a filled form
    the ledger may have lost."""
    now = _utc_now(now)
    try:
        written = datetime.fromtimestamp(Path(work_order_jsonl).stat().st_mtime, timezone.utc)
    except OSError:
        written = now
    claimed_at = _claim_date(min(written, now))
    out: list[TrackedRole] = []
    for o in _iter_jsonl(work_order_jsonl):
        raw_status = str(o.get("status") or "").strip()
        if not raw_status:
            continue
        company = str(o.get("company") or "").strip()
        role = str(o.get("role") or "").strip()
        if not company or not role:
            continue
        low = _STATUS_ALIASES.get(raw_status.lower(), raw_status.lower())
        reason = ""
        if low.startswith("skip"):
            status = "skipped"
            _, _, reason = raw_status.partition(":")
        elif low in STATUS_PRECEDENCE:
            status = low
        else:
            continue  # unknown token — leave for a human to look at
        key = role_key(company, role)
        if (ready_keys is not None and key not in ready_keys and status == READY_STATUS
                and str(o.get("resume_from") or "") == READY_STATUS
                and key != _old_role_key(company, role)):
            continue
        link = str(o.get("url") or "")
        found = _found_url(o.get("found_as"))      # the row's link is then the employer's
        out.append(TrackedRole(
            key=key, company=company, role=role,
            status=status, board=board_of(link), url=found or link,
            employer_url=link if found else "",
            reason=_clean_reason(reason), source="writeback",
            date=claimed_at if status == "claimed" else "",
        ))
    return out


def load_all_writeback(out_dir, *, now: datetime | None = None,
                       ready_keys: frozenset[str] | None = None,
                       every: list[TrackedRole] | None = None) -> list[TrackedRole]:
    """Harvest agent-written statuses from EVERY work-order file in out_dir: each
    per-site next-roles-<board>.jsonl plus the legacy combined next-roles.jsonl
    (an agent may still be finishing one written before the per-site upgrade).
    Deduped by key via merge_tracked; `every`, when given, is filled with the
    rows as written, before that (sync_tracker_statuses)."""
    groups = [load_writeback(p, now=now, ready_keys=ready_keys) for p in _work_order_jsonls(out_dir)]
    if every is not None:
        every += [replace(t) for g in groups for t in g]      # merge_tracked edits its own
    return merge_tracked(*groups) if groups else []


def _opening(t) -> tuple[str, str]:
    """(role_key, posting) of a queue row, a work-order item or a tracked role:
    what tells several openings of one title apart where the key cannot."""
    return getattr(t, "key", "") or role_key(t.company, t.role), _data._posting(t.url)


def waiting_forms(tracked: list[TrackedRole],
                  written: list[TrackedRole] = ()) -> set[tuple[str, str]]:
    """Each _opening whose filled form still waits for the person's Submit. The
    ledger (`tracked`) keeps one status per title, so for several openings of
    one the work-orders' own rows (`written`) say it: a pre-fill stays there
    from build to build. Not once anything else is written for its posting, or
    the ledger has another status that is not the agent's for another posting:
    a JOB_LOG line may well be about this one."""
    ledger = {t.key: t for t in tracked}

    def _settled(t: TrackedRole) -> bool:
        said = ledger.get(t.key, t)
        return said.status != READY_STATUS and (
            said.source != "writeback" or not said.url or _opening(said) == _opening(t))

    moved = {_opening(t) for t in written if t.status != READY_STATUS}
    return {_opening(t) for t in [*tracked, *written]
            if t.status == READY_STATUS and t.url and not _settled(t)} - moved


def drop_late_writeback(items: list[WorkOrderItem], out_dir: Path, *,
                        late: list[TrackedRole] | None = None,
                        every: list[TrackedRole] = ()) -> tuple[list[WorkOrderItem], list[TrackedRole]]:
    """Re-read the on-disk work-orders right before overwriting them and drop any
    item whose row gained a status since the run started. A browser agent may
    be working the previous work-order(s) WHILE this run tailors for minutes —
    without this second read its statuses would be clobbered by the overwrite
    and the same roles re-emitted status-empty (double-apply risk). Reads every
    per-site file (and the legacy one) via load_all_writeback, unless a
    precomputed `late` is passed (run() shares one read across all its sessions).
    Returns (surviving items renumbered, the late statuses to fold into the tracker).

    Membership alone is the wrong test once `ready-to-submit` rows are
    re-emitted. run() reads the on-disk work-orders TWICE — as `writeback`
    before the build and here after tailoring — so a `ready-to-submit`
    pre-fill the previous run wrote is present in BOTH reads; dropping every
    key seen late would delete each re-emitted row at write time, and the
    work-order would oscillate run to run (present, absent, present). So the
    rule is on the pair (resume_from, late status):
      - `resume_from == READY_STATUS` and the late status is exactly READY_STATUS
        → an unchanged pre-fill: KEEP it, rank preserved;
      - the key is present late with ANY other status → the agent moved it on
        (applied / handoff / skip) during the window: DROP it;
      - `resume_from == ""` (a fresh row) whose key is in `late` at all → DROP,
        as before — including a late `ready-to-submit`, which the tracker
        receives now and the next build re-emits at the top.
    A pre-fill is judged by what `every` (the rows `late` was merged from) says
    of its own posting, where it says anything: `late` holds one status per
    key, which may be another opening's of the same title."""
    if late is None:
        late = load_all_writeback(out_dir)
    if not late:
        return items, []
    late_by_key = {t.key: t.status for t in late}
    of_posting: dict[tuple[str, str], set[str]] = {}
    for t in every:
        of_posting.setdefault(_opening(t), set()).add(t.status)

    def _survives(item: WorkOrderItem) -> bool:
        late_status = late_by_key.get(role_key(item.company, item.role))
        if late_status is None:
            return True
        return (item.resume_from == READY_STATUS
                and of_posting.get(_opening(item), {late_status}) == {READY_STATUS})

    kept = [i for i in items if _survives(i)]
    for rank, item in enumerate(kept, start=1):
        item.rank = rank
    return kept, late


# ── Reconcile ──────────────────────────────────────────────────────────────────
def merge_tracked(*groups: list[TrackedRole]) -> list[TrackedRole]:
    """Merge tracked-role lists, deduping by key. On a key collision the
    highest-STATUS_PRECEDENCE status wins (applied > handoff > ready-to-submit >
    drafted > skipped > claimed); on a tie the earlier entry wins but empty
    detail fields are backfilled from the later one — except that the person's
    own claim (a JOB_LOG `## Claimed` entry) wins a tie with the agent's, since
    only the agent's claims expire (#178) and an absorbed person's claim would
    expire with it."""
    by_key: dict[str, TrackedRole] = {}
    for group in groups:
        for t in group:
            cur = by_key.get(t.key)
            if cur is None:
                by_key[t.key] = t
                continue
            person_over_agent = (t.status == cur.status == "claimed"
                                 and cur.source == "writeback" and t.source not in ("writeback", ""))
            if STATUS_PRECEDENCE.get(t.status, 0) > STATUS_PRECEDENCE.get(cur.status, 0) or person_over_agent:
                winner, loser = t, cur
            else:
                winner, loser = cur, t
            for field in ("board", "url", "reason", "date", "source"):
                if not getattr(winner, field) and getattr(loser, field):
                    setattr(winner, field, getattr(loser, field))
            if not winner.employer_url and _opening(winner) == _opening(loser):
                winner.employer_url = loser.employer_url
            by_key[t.key] = winner
    return list(by_key.values())


def _supersede_ready(tracker: list[TrackedRole], newer: list[TrackedRole]) -> list[TrackedRole]:
    """Drop from `tracker` every READY_STATUS entry whose key `newer` carries
    under a DIFFERENT status. merge_tracked resolves a collision by precedence,
    and ready-to-submit (4) outranks drafted (3), skipped (2) and claimed (1) —
    right when both are fresh reports, wrong when the ready entry is the
    previous run's ledger and the other is what the person just typed over the
    pre-fill. A status recorded on a re-emitted row is by construction newer
    than the pre-fill it replaced, so it must win whatever its rank; without
    this the ledger kept `ready-to-submit` over a `skip:<reason>`, and on the
    scored-export path (where the queue row stays Evaluated) the row was dropped
    one run and re-emitted ready the next — the oscillation drop_late_writeback
    exists to prevent, reached from the precedence side. `applied`/`handoff`
    already outrank READY_STATUS, so for them this is a no-op. Only READY_STATUS
    entries are dropped: every other tracked status is terminal or in-progress
    and never re-emitted, so nothing else can be typed over — and a claim needs
    no such rule, since it ranks below everything (STATUS_PRECEDENCE)."""
    moved = {t.key for t in newer if t.status != READY_STATUS}
    return [t for t in tracker if not (t.status == READY_STATUS and t.key in moved)]


def _expire_stale_claims(tracked: list[TrackedRole], *, now: datetime,
                         ttl_hours: float) -> tuple[list[TrackedRole], list[TrackedRole]]:
    """Split `tracked` into (kept, expired): a `claimed` entry from the agent's
    writeback whose stamp is at least `ttl_hours` old is expired, so the run
    that calls this re-offers its role as a fresh row (#178; see CLAIM_TTL_ENV).
    run() PRUNES the expired ones from the ledger rather than skipping them at
    build time, and that is load-bearing: merge_tracked keeps the first-seen
    date on a claimed-over-claimed tie, so a stale claim left in the ledger
    would hand a live re-claim its old timestamp and re-offer the role while
    a session was working it.

    Only `claimed` from source `writeback` is touched — never `handoff` (a
    signal aimed at the person) and never a JOB_LOG claim, which is re-parsed
    every run, so expiring it could only make it flicker. Of those: an undated
    entry (a ledger written before claims were stamped) is stamped `now` in
    place, which starts its clock; a date-only or unparseable date stays
    permanent (_claim_stamp), the stricter reading. Non-positive `ttl_hours`
    disables expiry and touches nothing (CLAIM_TTL_ENV for the why)."""
    if ttl_hours <= 0:
        return tracked, []
    kept: list[TrackedRole] = []
    expired: list[TrackedRole] = []
    for t in tracked:
        if t.status == "claimed" and t.source == "writeback":
            if not t.date.strip():
                t.date = _claim_date(now)
            else:
                stamp = _claim_stamp(t.date)
                if stamp is not None and now - stamp >= timedelta(hours=ttl_hours):
                    expired.append(t)
                    continue
        kept.append(t)
    return kept, expired


def reconcile(
    job_log_text: str,
    existing: list[TrackedRole],
    writeback: list[TrackedRole] | None = None,
    known_companies: set[str] | None = None,
) -> list[TrackedRole]:
    """Fold JOB_LOG.md + any agent writeback into the existing tracker. A
    ready-to-submit entry in `existing` that the writeback moved on (skip,
    claimed, drafted — not just the higher-ranked applied/handoff) is dropped
    first, since the writeback overwrote the pre-fill (_supersede_ready). So is
    the agent's own `handoff` for a posting whose form has been filled since: the
    person did what it was waiting for, a login say. Stale claims are run()'s to
    expire, after this (_expire_stale_claims)."""
    parsed = parse_job_log(job_log_text, known_companies=known_companies)
    writeback = writeback or []
    filled = {_opening(t) for t in writeback if t.status == READY_STATUS}
    existing = [t for t in existing if not (
        t.status == "handoff" and t.source == "writeback" and _opening(t) in filled)]
    return merge_tracked(_supersede_ready(existing, writeback), parsed, writeback)


# An application was sent, whoever sent it.
_SENT_STATUSES = frozenset({"Applied", "Responded", "Interview", "Offer", "Rejected", "Hired"})


def _sent_on_the_board(co: Path, cards: list[dict]) -> list[TrackedRole]:
    """The roles the board shows as applied to, as the ledger would hold them, with the
    employer's posting where a kit has found it. One the person sent by hand is
    recorded nowhere else, and its twin on another site must not go to an agent. Not
    Discarded or SKIP: the twin of a closed posting may be the live one."""
    from pipeline import employer_posting
    from pipeline.role_select import ApplyJob
    out = []
    for r in cards:
        if r.get("status_canonical") in _SENT_STATUSES:
            url = _data._row_url(r)
            kit = employer_posting.saved(co, ApplyJob(r["num"], r["company"], r["role"], url, None)) if url else None
            out.append(TrackedRole(key=role_key(r["company"], r["role"]), company=r["company"], role=r["role"],
                                   status="applied", url=url, source="board", employer_url=kit.url if kit else ""))
    return out


def already_given(co: Path, out_dir: Path, row: dict, url: str, *, found_at: str = "") -> str:
    """Why no agent is sent to `url` for `row`: the role that posting was already sent or
    worked on for, or, when it is not the row's own link (`found_at` is), any card that
    has it. "" when there is none. What `run` does for a build, for one role."""
    posting, own = _data._posting(url), (role_key(row["company"], row["role"]), _data._posting(found_at or url))
    others = [r for r in state_sync.board_rows(co / "data" / "applications.md") if r["num"] != row["num"]]
    sent = [t for t in _sent_on_the_board(co, others) if posting in (_data._posting(t.url), _data._posting(t.employer_url))]
    worked = [t for t in [*load_tracker(out_dir / DEFAULT_TRACKER_NAME), *load_all_writeback(out_dir)]
              if t.status != "skipped" and _opening(t) != own and _data._posting(t.employer_url or t.url) == posting]
    same = [(t.company, t.role) for t in [*sent, *worked]] + [
        (r["company"], r["role"]) for r in others if found_at and _data._posting(_data._row_url(r)) == posting]
    return "" if not same else (
        f"An agent would be sent to the same posting as for another role, {same[0][0]} - {same[0][1]}, "
        "and nobody should apply to one job twice. See that role's card first.")


def _left_to_the_person(theirs: list[QueueRole], tracked: list[TrackedRole], stale: list[TrackedRole],
                        forms: list[TrackedRole], cards: list[dict], queue: list[QueueRole], *,
                        looked: bool) -> list[tuple[TrackedRole, str]]:
    """(role, link) for each form filled in, or role started, at a posting no agent is
    given any more (`theirs`): no work-order brings it back, so `run` names it. One at
    the employer's own site comes back there, unless the lookup (`looked`) no longer
    gives it."""
    postings, titles = {_opening(q): q for q in theirs}, {_opening(q)[0]: q for q in theirs}
    on_a_card = {(role_key(r["company"], r["role"]), _data._posting(_data._row_url(r))) for r in cards}
    on_a_card |= {_opening(q) for q in queue}        # a scored export's rows may have no card
    left: dict[tuple[str, str], tuple[TrackedRole, str]] = {}
    for t in [*tracked, *stale, *forms]:
        # Its own card, or the title's once no card holds its posting. Never another
        # opening's: nobody filled that one in.
        mine = _opening(t) in postings
        q = postings.get(_opening(t)) or (None if _opening(t) in on_a_card else titles.get(t.key))
        if q is None or (t.status != READY_STATUS and (t.status, t.source) != ("claimed", "writeback")):
            continue
        at = t.employer_url or t.url or q.url
        if by_hand(at) or not mine or (looked and any(t is s for s in stale)):
            left.setdefault(_opening(t), (t, at))
    return list(left.values())


# Agent writeback statuses that surface in career-ops' applications.md (the UI
# Kanban / cloud tracker). handoff/claimed/drafted are transient or have no clean
# terminal state — they stay in role-status.jsonl for dedup only. So does
# ready-to-submit: career-ops has no canonical tracker state for "awaiting the
# person's click on Submit", and inventing one would put a row past Evaluated
# before anything was sent — which is exactly the transition this table exists
# to gate. The row stays Evaluated (so it stays in the queue and is re-emitted
# at the top of its session) and Applied is written when the agent or the person
# records `applied`.
_TRACKER_STATUS = {"applied": "Applied", "skipped": "SKIP"}


def sync_tracker_statuses(harvested: list[TrackedRole], applications_md, *,
                          recorded: dict[str, str] | None = None,
                          every: list[TrackedRole] = ()) -> int:
    """Reflect newly-actioned agent outcomes into career-ops' applications.md —
    the tracker the UI renders and the cloud maintains: applied -> Applied,
    skip -> SKIP. Only a role whose row is still ACTIONABLE (Evaluated) as the
    board shows it (state_sync.board_rows) is transitioned, so this NEVER
    downgrades or clobbers a further-along status (Applied/Responded/Interview/
    Offer/Rejected/Discarded/SKIP) — however it was set (agent, Kanban drag not
    yet pushed, cloud Refresh) — and it is idempotent (an already-reflected row
    is no longer Evaluated). A card the person moved back to Evaluated is open
    to a new outcome only: an old one, read again because a build for one site
    leaves the other sites' files alone, is not written over the move.
    `recorded` is {key: status}, the ledger as it was before this run.
    Rows are matched on the SAME normalized identity the handoff dedups on
    (role_key), so a legal-suffix / decoration difference between the writeback
    and the tracker (e.g. "Ryan, LLC / SWE - Remote" vs "Ryan / SWE") still
    resolves. Reuses the
    UI's record_status_changes, so the local Status cell is rewritten AND a
    pending cloud override — anchored on the tracker row's own identity, so it
    re-resolves against the cloud tracker — is queued (dispatched via the
    edit-tracker push). Handoff is local-only, so this only writes local state.

    Several tracker rows can share one role_key — two openings of one title,
    two titles one key cannot tell apart — and the outcome is the role the
    agent acted on, so it goes to the row whose posting is the one the agent
    wrote back, else to the one such row still Evaluated (_writeback_row),
    unless another already carries the outcome, when it may be that one's and
    nothing is written or said. Where none of that decides, nothing is written
    and the outcome is named, where it once went onto whichever such row the
    tracker listed last.
    role-status.jsonl records it either way. `harvested` holds one outcome per
    role_key, so with `every` (the rows it was merged from) an outcome written
    back for another opening of the same title also reaches its row, when its
    posting names one. Returns the number of tracker rows updated."""
    applications_md = Path(applications_md)
    if not applications_md.exists():
        return 0
    pending = [t for t in harvested if t.status in _TRACKER_STATUS]
    folded = _folded_outcomes(harvested, every)
    if not pending and not folded:
        return 0
    # Index the tracker by role_key -> row, reading each row's CURRENT status so
    # the write is gated on it (never trust role-status.jsonl, which non-handoff
    # channels don't update).
    tracker: dict[str, list[dict]] = {}
    for r in state_sync.board_rows(applications_md):
        tracker.setdefault(role_key(r["company"], r["role"]), []).append(r)
    # And each Status cell as the file has it, to tell a card moved back.
    in_file = {r["num"]: r["status_canonical"] for r in _data.parse_applications(applications_md)}
    changes, unplaced = [], []
    for i, t in enumerate(pending + folded):
        rows = tracker.get(t.key, [])
        if i >= len(pending):              # one of several openings: its own row or none
            marked = {num for num, *_ in changes}
            rows = [r for r in rows if len(rows) > 1 and r["num"] not in marked
                    and _data._posting(_data._row_url(r)) == _data._posting(t.url)]
        row = _writeback_row(rows, t.url, _TRACKER_STATUS[t.status])
        if isinstance(row, list):
            unplaced.append((t, row))
            continue
        if row is None or row.get("status_canonical") != _ACTIONABLE_STATUS:
            continue                       # absent, or no longer actionable (don't clobber)
        outcome, cell = _TRACKER_STATUS[t.status], in_file.get(row["num"])
        had = (recorded or {}).get(t.key, "")
        # Old: the ledger had it or, where it keeps a status that ranks higher
        # (a skip that followed a `handoff`), the cell already says it.
        outranked = STATUS_PRECEDENCE.get(had, 0) > STATUS_PRECEDENCE[t.status]
        old = had == t.status or (outranked and cell == outcome)
        if old and (row.get("pending") or cell != _ACTIONABLE_STATUS):
            continue                       # and the person has moved the card back
        changes.append((row["num"], outcome, row["company"], row["role"]))
    _data.record_status_changes(applications_md, changes)   # no-ops on []
    if unplaced:
        said = "; ".join(
            f"{t.company} - {t.role} ({t.status}, "
            f"{'posting ' + t.url if t.url else 'no posting written back'}): rows "
            + ", ".join(str(r["num"]) for r in rows) for t, rows in unplaced)
        print(f"[handoff] applications.md: {len(unplaced)} outcome(s) not marked, since "
              "several Evaluated rows share the role and the posting written back names none "
              f"of them, or several; set each on the board: {said}")
    return len(changes)


def _folded_outcomes(harvested: list[TrackedRole],
                     every: list[TrackedRole]) -> list[TrackedRole]:
    """The outcomes in `every` that `merge_tracked` folded into another
    posting's under one role_key, one for each posting."""
    kept = {_opening(t) for t in harvested}
    apart: dict[tuple[str, str], list[TrackedRole]] = {}
    for t in every:
        if t.url and _opening(t) not in kept:
            apart.setdefault(_opening(t), []).append(t)
    merged = [merge_tracked(ts)[0] for ts in apart.values()]
    return [t for t in merged if t.status in _TRACKER_STATUS]


def _writeback_row(rows: list[dict], url: str, status: str):
    """Which of the tracker rows sharing a writeback's role_key it names, the
    outcome being `status` (the tracker status it writes): the one row there
    is; else the rows whose posting is the writeback's URL — by their newest
    evaluation's URL (of several, one posting and so one role: the last still
    Evaluated, else the last), then the one row whose Notes still hold it,
    `data.row_locator`'s order; else, among the rows left, the one still
    Evaluated, the only kind an outcome is written onto — unless one of them
    already carries `status`, when the outcome may be that one's, written by
    the person or an earlier run. None when no row is the one; the list of
    candidates when two or more could be and nothing tells them apart."""
    if len(rows) <= 1:
        return rows[0] if rows else None

    def open_(rs):
        return [r for r in rs if r.get("status_canonical") == _ACTIONABLE_STATUS]
    if want := _data._posting(url):
        newest = [r for r in rows if _data._posting(_data._row_url(r)) == want]
        if newest:
            return (open_(newest) or newest)[-1]
        held = [r for r in rows if any(_data._posting(u) == want
                                       for u in notes_urls(r.get("notes") or ""))]
        if len(held) == 1:
            return held[0]
        rows = held or rows
    if any(r.get("status_canonical") == status for r in rows):
        return None
    left = open_(rows)
    return left if len(left) > 1 else (left[0] if left else None)


# ── Work-order ─────────────────────────────────────────────────────────────────
def build_work_order(
    queue: list[QueueRole],
    tracker: list[TrackedRole],
    board: str = "both",
    limit: int | None = None,
    *,
    skipped: list[QueueRole] | None = None,
    forms: set[tuple[str, str]] | None = None,
) -> list[WorkOrderItem]:
    """The scored queue minus every key already in the tracker, board-filtered,
    ranked by score descending, numbered from 1.

    One tracked status is re-emitted rather than subtracted: a queue role whose
    tracker key carries READY_STATUS (the agent filled and reviewed the form
    and stopped before Submit) comes back FIRST — ahead of every fresh role, in
    score order among themselves — with `resume_from` set and its `status`
    PRE-FILLED to `ready-to-submit`, so an untouched row folds back unchanged
    on the next run (idempotent) and the person sees what is waiting on them
    before anything new. Only a role still in the QUEUE is re-emitted: the
    queue is what is still actionable, so a ready role whose tracker row has
    since moved on (Applied by hand, Discarded by the re-check) stays in
    role-status.jsonl and is not sent back to the agent.

    Of several openings with one title, which share a key, every one whose
    form is filled (`forms`, from waiting_forms; the tracker's own when not
    given) comes back. Only where there is none is one offered, the
    best-ranked: a second application to one job is worse than an opening
    left to the person, whom `run` names the others to (other_openings).

    A role the evaluator decided to Skip (#183) is never a fresh role: the
    evaluation's own verdict is that the candidate should not apply, which is
    why it is left out rather than demoted like `area`. Its filled form still
    comes back, though: it is waiting on the person, and whether to click
    Submit is theirs to decide, so dropping it would lose the form without a
    word. When `skipped` is given, the queue rows left out for a Skip are
    appended to it — only those that would otherwise have been fresh, so a Skip
    already tracked or re-emitted is not counted twice — for the count `run`
    prints and the work-order header states."""
    ready_keys = {t.key for t in tracker if t.status == READY_STATUS}
    touched = {t.key for t in tracker} - ready_keys
    # Secondary index: paren-stripped key → the qualifier sets seen for it.
    # A queue role matches a tracked one when the stripped keys agree AND the
    # parenthetical qualifiers don't CONFLICT (one side subtitle-free matches;
    # "(Backend)" vs "(Frontend)" stays two distinct roles). Built from the
    # EXCLUDED entries only: a ready form is matched on its exact key below, and
    # indexing it here made a queue title re-worded since the form was filled
    # ("SWE" → "SWE (Remote)") its fuzzy cousin — dropped, and counted as
    # neither "to finish" nor "excluded". It is emitted fresh instead.
    touched_stripped: dict[str, list[frozenset[str]]] = {}
    for t in tracker:
        if t.status == READY_STATUS:
            continue
        touched_stripped.setdefault(_stripped_key(t.company, t.role), []).append(
            _paren_texts(t.role))

    def _fuzzy_touched(q: QueueRole) -> bool:
        qualifier_sets = touched_stripped.get(_stripped_key(q.company, q.role))
        if qualifier_sets is None:
            return False
        q_parens = _paren_texts(q.role)
        return any(_one_scope(q_parens, t_parens) for t_parens in qualifier_sets)

    ready: list[QueueRole] = []
    fresh: list[QueueRole] = []
    seen: set[str | tuple[str, str]] = set()
    if forms is None:
        forms = waiting_forms(tracker)
    # Filled forms first, then best-ranked: `seen` leaves out the rest of a title.
    for q in sorted(queue, key=lambda q: (_opening(q) not in forms, bool(q.area), -q.score)):
        if not q.company or not q.role:
            continue
        # The queue's own status column is a second signal (rows can carry
        # tracker statuses from the export) — honor it via the tracker's
        # canonicalizer so aliases ("Evaluada") count too. Exclude any KNOWN
        # acted-on state (Responded/Interview/Applied/… all canonicalize to a
        # non-blank value ≠ Evaluated); a blank/unset status stays fresh (the
        # export's fresh rows are Evaluated, and an unknown blank is not a known
        # acted-on state). Re-applying to a responded company is worse than a
        # missed fresh role.
        cs = _data.canonical_status(q.status)
        if cs and cs != _ACTIONABLE_STATUS:
            continue
        if board != "both" and q.board != board:
            continue
        key, opening = role_key(q.company, q.role), _opening(q)
        if opening in forms and opening not in seen:
            seen.update((key, opening))
            ready.append(q)
            continue
        if key in seen:
            continue
        if key in ready_keys:            # exact key only — a fuzzy cousin is a different form
            seen.add(key)
            ready.append(q)
            continue
        if key in touched or _fuzzy_touched(q):
            continue
        if q.skip_decided:
            if skipped is not None:
                skipped.append(q)
            continue
        seen.add(key)
        fresh.append(q)

    ready.sort(key=lambda q: q.score, reverse=True)
    # Reachable roles first, then by score (#180). Ready rows are NOT reordered:
    # the form is already filled and waiting on the person, so where the job is
    # stopped being a reading-order question the moment that happened.
    fresh.sort(key=lambda q: (bool(q.area), -q.score))
    # Non-positive limit means "no limit": --limit 0 must not empty the
    # work-order, and --limit -3 must not slice off the 3 lowest (review L1).
    # The cap applies to the whole list, ready rows first — a form waiting on
    # the person is never cut in favour of a fresh role.
    ordered = [(q, READY_STATUS) for q in ready] + [(q, "") for q in fresh]
    if limit and limit > 0:
        ordered = ordered[:limit]

    return [
        WorkOrderItem(
            rank=i + 1, num=q.num, score=q.score, company=q.company, role=q.role,
            board=q.board, url=q.url,
            status=resume_from, report=q.report, report_num=q.report_num,
            easy_apply=q.easy_apply and not q.employer_url, resume_from=resume_from,
            area=q.area, employer_url=q.employer_url,
        )
        for i, (q, resume_from) in enumerate(ordered)
    ]


def other_openings(queue: list[QueueRole], tracker: list[TrackedRole],
                   offered: list[WorkOrderItem]) -> list[QueueRole]:
    """The queue rows left out of the work-orders because another posting has
    their role_key and is `offered`, or in the ledger. That key cannot tell two
    openings of one title from two copies of one, and a second application is
    the worse mistake, so none is offered; but each may be a separate opening
    nobody has applied to, so `run` names them."""
    named: dict[str, set[str]] = {}
    for key, posting in map(_opening, [*offered, *tracker]):
        if posting:
            named.setdefault(key, set()).add(posting)
    # A card already sent also holds back its title when it has no link, or when only a
    # bracket tells the two titles apart (build_work_order's _fuzzy_touched).
    sent: dict[str, list[frozenset[str]]] = {}
    for t in tracker:
        if t.source == "board":
            named.setdefault(t.key, set())
            sent.setdefault(_stripped_key(t.company, t.role), []).append(_paren_texts(t.role))
    out = []
    for q in queue:
        key, posting = _opening(q)
        status = _data.canonical_status(q.status) or _ACTIONABLE_STATUS
        twin = key in named or any(_one_scope(_paren_texts(q.role), s)
                                   for s in sent.get(_stripped_key(q.company, q.role), ()))
        if (twin and posting not in named.get(key, ())
                and not q.skip_decided and status == _ACTIONABLE_STATUS):
            out.append(q)
    return out


def _without_sent_forms(queue: list[QueueRole], tracked: list[TrackedRole], forms: set[tuple[str, str]],
                        applications_md: Path, theirs=()) -> list[QueueRole]:
    """`queue` less the openings that would come back as a form nobody filled:
    the ledger's `ready-to-submit` for their title is another posting's, whose
    own card has left Evaluated (the person clicked Submit and marked it), or
    which is the person's to finish (`theirs`), and which therefore is not in the
    queue to come back itself. They are `other_openings`'s to name."""
    cards: dict[tuple[str, str], set[str]] = {}
    for r in state_sync.board_rows(applications_md) if applications_md.exists() else []:
        at = role_key(r["company"], r["role"]), _data._posting(_data._row_url(r))
        cards.setdefault(at, set()).add(r.get("status_canonical", ""))
    sent = {t.key for t in tracked if t.status == READY_STATUS
            and (_ACTIONABLE_STATUS not in cards.get(_opening(t), {_ACTIONABLE_STATUS})
                 or _opening(t) in {_opening(q) for q in theirs})}
    return [q for q in queue if _opening(q)[0] not in sent or _opening(q) in forms]


def build_sessions(
    queue: list[QueueRole],
    tracker: list[TrackedRole],
    limit: int | None = None,
    *,
    skipped: list[QueueRole] | None = None,
    forms: set[tuple[str, str]] | None = None,
) -> dict[str, list[WorkOrderItem]]:
    """Partition the fresh work-order into one session per site the scraper
    searches from — so a browser agent can log into each site once and work its
    roles. Reuses build_work_order (all the dedup/fuzzy/status logic and its
    tests) to get the globally-deduped, score-descending list, then groups by
    board and applies `limit` PER SESSION (each site capped independently),
    renumbering ranks 1..N within each session. A fresh company::role key appears in
    exactly one session because build_work_order dedups globally first.
    `skipped` and `forms` are build_work_order's, passed through."""
    ranked = build_work_order(queue, tracker, board="both", limit=None, skipped=skipped,
                              forms=forms)
    sessions: dict[str, list[WorkOrderItem]] = {}
    for item in ranked:                       # already score-descending
        sessions.setdefault(item.board, []).append(item)
    for board, items in sessions.items():
        # Same non-positive-means-no-limit guard as build_work_order (review L1).
        if limit and limit > 0:
            items = items[:limit]
        for rank, item in enumerate(items, start=1):
            item.rank = rank
        sessions[board] = items
    return sessions


def enrich_with_resumes(items: list[WorkOrderItem], tailor_fn, *, min_score: float,
                        workers: int = 1) -> list[WorkOrderItem]:
    """Optionally attach a pre-tailored, candidate-named resume file to each row
    scoring >= min_score. `tailor_fn(item) -> str|Path|None` does the actual
    tailoring (see _make_tailor_fn). A tailoring failure or decline NEVER drops
    or blocks a row — the agent just tailors that one itself.

    Rows are independent (LLM call + JD fetch + render each), so `workers` > 1
    runs them through a bounded thread pool — same shape as batch_evaluate's
    worker pool. Default 1 keeps library callers/tests deterministic.

    Every row at or above the line is tailored, two roles at one company
    included: each opening's résumé has a file of its own (its apply kit,
    pipeline/kit_files.py — two openings a careers page shares included). One
    row per KIT: two rows naming one kit (a job board's posting listed twice)
    would build into one folder, at once under the pool, and both point at
    whichever finished last — so only the best-ranked of them gets a
    pre-tailored file, and the agent tailors the other itself."""
    from pipeline.kit_files import kit_key

    eligible: list[WorkOrderItem] = []
    seen: set[str] = set()
    for i in items:                      # items arrive rank-ordered (best first)
        if i.score < min_score:
            continue
        try:
            kit = kit_key(i.url, i.role)
        except ValueError:
            kit = ""                     # no posting: the tailor says why it has no file
        if kit in seen:
            continue
        seen.add(kit)
        eligible.append(i)

    def _one(item: WorkOrderItem) -> None:
        try:
            path = tailor_fn(item)
        except Exception as e:
            print(f"[handoff] tailor failed for {item.company} ({type(e).__name__}: {e}) — "
                  "row kept without a resume file")
            return
        if path:
            item.resume_pdf = str(path)

    if workers <= 1 or len(eligible) <= 1:
        for item in eligible:
            _one(item)
        return items

    # Prime on the first row synchronously so the tailor's one-time setup (the
    # source-docx one-page baseline render, provider detection) warms once
    # instead of racing across the pool.
    _one(eligible[0])
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(_one, eligible[1:]))
    return items


def _make_tailor_fn(career_ops: Path, out_dir=None):
    """The real tailor adapter: builds each row's résumé from the handoff
    PROFILE.md via resume_content.generate_for_job (LLM → grounded content-JSON →
    one-page fit → cached PDF). out_dir is where PROFILE.md lives (defaults to the
    handoff dir). Lazy imports so the handoff stage itself never needs python-docx
    unless --tailor is used.

    All rows share ONE caller. The pacing reason this started as no longer
    applies — gemini_limits keys its limiter and budget on the MODEL now
    (`_pacer_for`), precisely so a caller built per row (or per UI request)
    can't hand each one its own full budget. What sharing still buys is the
    resolution itself: one provider/key check and one client, rather than one
    per row. Resolution is deferred to the first actual LLM invocation, so a
    fully cached run still works with no provider key configured."""
    import threading
    # The build stack (python-docx, pdfplumber) asked for here, so a machine
    # without it is told once that --tailor is unavailable (run's ImportError)
    # rather than once per row: resume_content imports it only to build.
    from pipeline import resume_build  # noqa: F401
    from pipeline import resume_content
    from pipeline import resume_tailor as rt
    from pipeline.role_select import ApplyJob

    out_dir = Path(out_dir) if out_dir else default_out_dir()
    lock = threading.Lock()
    cell: list = []

    def shared_caller(system: str, user: str) -> str:
        with lock:
            if not cell:
                # A failed build is kept too: building one can start a process
                # (an agent CLI's sign-in check), so it is tried once a run.
                try:
                    cell.append(rt._resolve_caller(None, None))
                except Exception as exc:
                    cell.append(exc)
        if isinstance(cell[0], Exception):
            raise cell[0]
        return cell[0](system, user)

    def tailor(item: WorkOrderItem):
        # report_path feeds generate_for_job's proof-point branch (report_base
        # defaults to career_ops, where the path is rooted) so tailoring uses the
        # evaluation report, not JD text alone.
        job = ApplyJob(num=item.num, company=item.company, role=item.role,
                       url=item.url, score=item.score, report_path=item.report,
                       report_num=item.report_num)
        return resume_content.generate_for_job(career_ops, job, profile_dir=out_dir,
                                               caller=shared_caller)

    return tailor


def _as_row(item: WorkOrderItem) -> dict:
    """A row as the agent reads it. One with the employer's link has that as its
    `url`, and the posting it was found as beside it (load_writeback)."""
    row = asdict(item)
    if employer := row.pop("employer_url"):
        row |= {"url": employer, "found_as": _found_as(item.url)}
    return row


def render_work_order_jsonl(items: list[WorkOrderItem]) -> str:
    """One compact JSON object per line, machine-consumable by any agent."""
    return "\n".join(json.dumps(_as_row(i), ensure_ascii=False) for i in items) + ("\n" if items else "")


# The agent-facing writeback vocabulary, stated ONCE — the work-order .md, the
# batch kickoff prompt, and the per-role prompt all render from this, and
# load_writeback() is the parser that accepts it. A status added/renamed here
# and in STATUS_PRECEDENCE/load_writeback is the whole change — plus _TRACKER_STATUS
# if the new status is a terminal outcome that should surface in applications.md.
WRITEBACK_STATUSES = (
    ("claimed", "you are working on it now (claim-before-apply when sessions run in parallel), "
                "not an outcome: overwrite it with one when you finish"),
    (READY_STATUS, "form filled and reviewed, stopped before Submit — the person clicks Submit, "
                   "then sets `applied`"),
    ("applied", "submitted successfully"),
    ("handoff", "blocked on something only the person can do (login, CAPTCHA, verification code)"),
    ("skip:<reason>", "evaluated and passed on (keep the reason short)"),
)


def _status_legend_md() -> list[str]:
    """The writeback vocabulary as markdown bullets — shared by the work-order
    header and the folder README so their legends can't diverge."""
    return [f"- `{token}` — {gloss}" for token, gloss in WRITEBACK_STATUSES]


# The closing promise the work-order header and the README both make — stated once
# so the load-bearing "we fold your statuses back" guarantee can't drift. Kept
# general (role-status.jsonl dedups ALL statuses); the applications.md reflection
# is a partial, separate mechanism (applied/skip only) and isn't claimed here.
# The two exceptions are stated with it: a ready-to-submit row is folded too, but
# it is re-emitted at the top until the person records applied; and a claim
# nothing replaced expires (CLAIM_TTL_ENV), so its role comes back fresh. The
# number is the default, not the env's value: a constant can't resolve the env,
# and the env name beside it says where a different number would come from.
_CLAIM_EXPIRY_NOTE = (
    f"a claim nothing replaces is forgotten after {DEFAULT_CLAIM_TTL_HOURS:g} hours "
    f"by default ({CLAIM_TTL_ENV}), and its role comes back as a fresh row — the "
    "session that claimed it may have submitted before it stopped, so check the "
    "site's own list of your applications before applying to a role that came back"
)
_WRITEBACK_FOLD_NOTE = (
    "The next pipeline run folds these statuses into the tracker, so recorded roles "
    f"never reappear — except `{READY_STATUS}`, which comes back at the top until the "
    "candidate clicks Submit and `applied` is recorded. `claimed` is the other "
    f"exception: {_CLAIM_EXPIRY_NOTE}."
)

# The instruction beside every re-emitted ready-to-submit row, addressed to the
# AGENT: the row is waiting on the candidate, and the one thing the policy that
# produced it forbids is the click. The md is headed "for a browser agent" and
# read top-down, so a ready block that only said "click Submit" told the agent
# to do exactly that. Stated once so the md and the README can't disagree.
READY_AGENT_NOTE = (
    "Agent: leave these rows alone — do not submit them. They are waiting on the "
    "candidate, who checks the form, clicks Submit and records `applied` (or "
    "`skip:<reason>`)."
)


# The md heading the re-emitted ready-to-submit rows sit under — addressed to the
# person, because the rows are waiting on them, not on the agent.
READY_HEADING = "## Waiting for you: form filled — open it, check it, click Submit"
EASY_APPLY_TAG = "Easy Apply"
_MD_TABLE_HEAD = (
    "| # | Score | Company | Role | Board | Apply | Where | URL |",
    "|---|-------|---------|------|-------|-------|-------|-----|",
)


def _md_row(i: WorkOrderItem) -> str:
    tag = EASY_APPLY_TAG if i.easy_apply else ""
    # Blank for every reachable row, like the Apply column: a mark that fires on
    # most rows is wallpaper, and these sort last anyway.
    where = f"{OUT_OF_AREA_TAG} — {i.area}" if i.area else ""
    return (f"| {i.rank} | {i.score:g} | {i.company} | {i.role} | {i.board} | {tag} | "
            f"{where} | {i.employer_url or i.url} |")


def _out_of_area_note(fresh: list[WorkOrderItem]) -> list[str]:
    """The one line explaining why the tail of the table is the tail — emitted
    only when there IS a tail, so a work-order with nothing out of area reads
    exactly as it did before."""
    n = sum(1 for i in fresh if i.area)
    if not n:
        return []
    return [f"The last {n} need someone on site somewhere the candidate has not said "
            f"they can work ({OUT_OF_AREA_TAG} in `Where`) — they sort last for that "
            f"reason alone. Do NOT prepare or submit these, whatever the submit policy "
            f"above says: they are blocked on the candidate, not on you, so record "
            f"`handoff` and move on. Not `ready-to-submit` — that one comes back at the "
            f"TOP of the next work-order, which would undo the demotion."]


def render_work_order_md(items: list[WorkOrderItem], *, board: str = "both",
                         total_queue: int, touched: int, skipped: int = 0,
                         policy: str | None = None) -> str:
    """Human/agent-readable work-order for one site's session, with a short
    how-to header (stating the submit policy), the status legend, then the
    ready-to-submit rows under READY_HEADING FIRST and the fresh rows after.
    `touched` is the count of tracked roles EXCLUDED (ready ones are not — they
    are in `items`); `skipped` the queued roles left out because the evaluation
    decided Skip (#183), stated only when there are any, since they are in
    `total_queue` and nowhere else. Names THIS site's jsonl as the writeback
    target. Agent-agnostic — never names a specific browser agent."""
    jsonl_name = f"{_work_order_stem(board)}.jsonl"
    site = _site_prefix(board)
    ready = [i for i in items if i.resume_from == READY_STATUS]
    fresh = [i for i in items if i.resume_from != READY_STATUS]
    lines = [
        f"# Work order — fresh {site}roles for a browser agent",
        "",
        f"{len(fresh)} fresh {site}roles (of {total_queue} scored; {len(ready)} to finish, "
        f"{touched} excluded"
        + (f", {skipped} the evaluation decided to Skip" if skipped else "") + ").",
        "Work top-down: the score sets your reading order, nothing more — judge each role from the live posting.",
        *_out_of_area_note(fresh),
        policy_line(policy),
        "",
        "For each role: open the URL, qualify it against the profile, tailor the resume,",
        f"apply per the submit policy, then record the outcome in `{jsonl_name}` by setting",
        "that row's `status` field:",
        "",
        *_status_legend_md(),
        "",
        _WRITEBACK_FOLD_NOTE,
        f"The `Apply` column marks a board-hosted one-click application (`{EASY_APPLY_TAG}`).",
        "",
    ]
    if ready:
        lines += [
            READY_HEADING,
            "",
            f"These rows carry `status: {READY_STATUS}` already — the form is filled and",
            "reviewed. Nothing was sent.",
            READY_AGENT_NOTE,
            "",
            *_MD_TABLE_HEAD,
            *(_md_row(i) for i in ready),
            "",
            "## Fresh roles",
            "",
        ]
    lines += [*_MD_TABLE_HEAD, *(_md_row(i) for i in fresh), ""]
    return "\n".join(lines)


_PROFILE_README_LINES = (
    f"`{HANDOFF_PROFILE}` is the candidate's living master: identity, a",
    "metric-carrying fact bank, an honesty-rated skills inventory, and the",
    "standing answers to the questions applications keep asking (work",
    "authorization, compensation, location). Qualify and",
    f"tailor every role against it. **Grow it:** when you learn a new fact or",
    "answer a new application question, write it back into the matching section",
    f"of `{HANDOFF_PROFILE}` so the next run is smarter — that's the whole point.",
    f"**Never** write self-identification answers (gender, race or ethnicity,",
    "veteran or disability status, pronouns, EEO) into it: the model that scores",
    "the candidate reads this file. Decline, or choose \"prefer not to answer\";",
    "if a form requires a value, record `handoff` so the candidate answers it.",
)
# Before career-ops has a CV to seed it from (#283). A file the agent wrote
# here would outrank the CV for every reader from then on, so it is told not to.
_PROFILE_NOT_SEEDED_README_LINES = (
    f"`{HANDOFF_PROFILE}` isn't seeded yet: it appears here once the Setup wizard has",
    "the candidate's résumé. Until then work from the résumé, and **don't create or",
    f"edit `{HANDOFF_PROFILE}`** — a file you wrote would outrank the résumé on every",
    "later run.",
)


def render_handoff_readme(*, policy: str | None = None, profile_seeded: bool = True) -> str:
    """The standing agent-instructions file written into the handoff dir on
    every bootstrap. Explains the work-order files, the submit policy in effect
    and the writeback loop, generated from SUBMIT_POLICIES / WRITEBACK_STATUSES
    so neither legend can drift. Agent-agnostic — ships to every user."""
    policy = _resolve_policy(policy)
    return "\n".join([
        "# Browser-agent work-orders",
        "",
        "This folder is where the job-search pipeline drops **work-orders** for a",
        "browser agent to apply from. Work them; the pipeline reads your outcomes",
        "back on the next run.",
        "",
        "## Files",
        "- `next-roles-<site>.jsonl` / `.md` — one ranked work-order per job site",
        "  (glassdoor, dice, other, …). The `.jsonl` is what the agent edits;",
        "  the `.md` is a human-readable copy. Work one site at a time, top-down.",
        "- `role-status.jsonl` — the pipeline's dedup tracker. Don't hand-edit it.",
        "",
        "## Submit policy",
        policy_line(policy),
        "",
        "The policies (set `HANDOFF_SUBMIT_POLICY` in `.env`, or the Setup wizard's",
        "Submit policy field; this file is rewritten with the active one on every run):",
        "",
        *(f"- `{pid}` — {gloss}" + (" **(active)**" if pid == policy else "")
          for pid, gloss in SUBMIT_POLICIES.items()),
        "",
        f"A row stopped before Submit carries `status: {READY_STATUS}` and comes back at",
        "the TOP of its site's work-order on every run, under the heading",
        f"\"{READY_HEADING[3:]}\", until the candidate clicks Submit and records `applied`.",
        READY_AGENT_NOTE,
        f"No work-order links to {BY_HAND_NAMES}: the candidate applies there",
        "themselves. A row with a `found_as` was found on one of them, and its `url` is",
        "the employer's own posting: apply only there, and leave `found_as` as it is. If a",
        "posting sends you back there, or to a site named above, to apply, record `handoff`.",
        "",
        "## Working a session",
        "For each row in a site's `next-roles-<site>.jsonl`: open its `url`, judge fit",
        "from the live posting (the score only sets reading order), tailor the resume,",
        "apply through the browser per the submit policy above, then record the",
        "outcome in that row's `status`:",
        "",
        *_status_legend_md(),
        "",
        _WRITEBACK_FOLD_NOTE,
        "",
        "## Your profile — the living master",
        *(_PROFILE_README_LINES if profile_seeded else _PROFILE_NOT_SEEDED_README_LINES),
        "",
        f"To rebuild or override a role's résumé, follow `{HANDOFF_RESUME_RUNBOOK}` (the",
        "content-JSON schema, the one-page fill target, and the tailoring rules).",
        "",
    ])


# The content-JSON schema shown in the seeded RESUME-RUNBOOK.md. Kept literal (not
# imported from resume_content._SCHEMA) so seeding never pulls in python-docx or the
# handoff↔resume_content import cycle — keep the two in sync if the schema changes.
_RESUME_SCHEMA_BLOCK = '''```json
{
  "name": "Full Name",
  "contact": "email · phone · City, ST · linkedin.com/in/… · github.com/…",
  "summary": "2-3 lines of prose",
  "skills": [{"label": "Languages", "items": "Python · Go · SQL"}],
  "experience": [{"org": "Employer", "dates": "2022 – Present", "role": "Title",
                  "loc": "City, ST", "bullets": ["a quantified achievement", "…"]}],
  "projects_heading": "Selected Projects",
  "projects": [{"org": "Project", "role": "stack / subtitle", "bullets": ["…"]}],
  "projects_first": false,
  "education": ["B.S. Field — School", "Certification"]
}
```'''


def render_resume_runbook(*, profile_seeded: bool = True) -> str:
    """The seeded résumé RUN_BOOK: how the pipeline builds each role's résumé from
    PROFILE.md, and how a capable agent can rebuild or override one. Docs only,
    agent-agnostic — the pipeline is the runnable builder; this is the recipe."""
    from pipeline.resume_fit import TARGET_HI, TARGET_LO
    band = f"{int(TARGET_LO * 100)}–{int(TARGET_HI * 100)}%"   # the aim band, single-sourced
    return "\n".join([
        "# Résumé build — how it works, and how to rebuild",
        "",
        "A role in a `next-roles-<site>.jsonl` work-order may carry a `resume_pdf`: a",
        f"one-page PDF the pipeline already tailored for that role from `{HANDOFF_PROFILE}`.",
        "Upload it as-is. This file explains how those are built so you can rebuild or",
        "override one when you want to.",
        "",
        *(() if profile_seeded else (
            f"**`{HANDOFF_PROFILE}` isn't seeded yet**, so nothing below can run: it appears",
            "once the Setup wizard has the résumé. Don't create it yourself.",
            "")),
        "## The model",
        "A résumé is a **content-JSON** rendered to a **one page** PDF. The pipeline reads",
        f"`{HANDOFF_PROFILE}`, has an LLM produce a content-JSON tailored to the posting",
        "(using ONLY facts in the profile, keeping every metric verbatim, adding/removing",
        f"skills to match the JD), then renders it and auto-fits the layout so it fills",
        f"**{band} of one page**. What is still too long loses the last bullets of its",
        "longest lists.",
        "",
        "## Content-JSON schema",
        _RESUME_SCHEMA_BLOCK,
        "- `skills[].items` is a `·`-separated string; `experience`/`projects` are ordered",
        "  best/most-relevant first; `projects_first: true` hoists projects above experience",
        "  (use it for AI or projects-forward roles).",
        "",
        "## Rules (the same ones the pipeline follows)",
        f"- Ground everything in `{HANDOFF_PROFILE}`. Never invent an employer, date, title,",
        "  or metric. Every line you use keeps its numbers verbatim.",
        "- Tailor emphasis to the JD: add the skills it asks for that the profile supports,",
        "  drop the irrelevant ones (honesty tiers — only Strong/Solid skills).",
        f"- Honor any candidate-specific tailoring rules in `{HANDOFF_PROFILE}` (which role to",
        "  lead with, phrasing preferences, and so on).",
        f"- One page, filled {band}. Prefer real substance over padding, and in every list",
        "  put what matters most for the job first.",
        "",
        "## Rebuilding",
        "- **Re-run the pipeline** (rebuilds every role's résumé from the current profile and",
        "  refreshes the cached PDFs; a role is rebuilt when its role or the profile changes):",
        "  `./run.sh --skip-scrape --skip-filter --handoff --handoff-tailor`",
        "- **Build one yourself:** produce a content-JSON per the schema above from the",
        "  profile + the posting, render it to a one-page PDF with any docx/PDF tooling, and",
        f"  check it fills ~{band} of one page. Cached résumés live in each posting's apply",
        "  kit, `career-ops/output/kits/<id>/resume.pdf`.",
        "",
    ])


# ── The living PROFILE.md ───────────────────────────────────────────────────────
# The browser agent's single source of truth, seeded once from what the user
# already told career-ops (cv.md + config/profile.yml) and grown by the agent from
# there. Structure mirrors a hand-built master profile: identity, a metric-carrying
# fact bank, an honesty-rated skills inventory, the standing form-answers, and the
# tailoring rules — so a role can be qualified and a résumé built without re-asking
# the user anything.

# The section titles that open a résumé's experience/projects body — matched as a
# whole line (bare or as a `## …` heading), case-insensitively. This is a
# best-effort list of COMMON section names, not one résumé's layout; when none
# matches, the fact bank falls back to the whole body, so experience/metrics are
# NEVER dropped — the list only makes the common case section more cleanly.
_EXPERIENCE_MARKERS = re.compile(
    r"^\s*#{0,6}\s*(AI ENGINEERING|ENGINEERING|PROFESSIONAL EXPERIENCE|WORK EXPERIENCE|"
    r"EXPERIENCE|EMPLOYMENT( HISTORY)?|WORK HISTORY|CAREER( HISTORY)?|"
    r"SELECTED PROJECTS|PROJECTS|OPEN SOURCE)\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _cv_section_span(lines: list[str], heads: tuple[str, ...]) -> tuple[int, int]:
    """Where a cv.md section sits: the index of the first line the earliest of
    `heads` matches, and that of the next markdown heading or experience marker.
    (0, 0) without one, or with nothing under it: what its heading says ("Skills
    (Epic, Excel)") then stays in the fact bank."""
    stop = re.compile(r"^\s*#{1,6}\s+\S")
    start = next((i for head in heads for i, ln in enumerate(lines)
                  if re.match(head, ln, re.IGNORECASE)), None)
    if start is None:
        return 0, 0
    end = next((i for i in range(start + 1, len(lines))
                if stop.match(lines[i]) or _EXPERIENCE_MARKERS.match(lines[i])), len(lines))
    return (start, end) if any(ln.strip() for ln in lines[start + 1:end]) else (0, 0)


def _cv_section_body(lines: list[str], span: tuple[int, int]) -> str:
    """The lines under a section's heading. Best-effort — an unrecognized layout
    returns "" (the content is still carried whole by _cv_experience_body)."""
    return "\n".join(lines[span[0] + 1:span[1]]).strip()


def _summary_heads(name: str) -> tuple[str, ...]:
    """A `## <name>` heading, whatever follows it, else a line that is only the name."""
    return rf"^\s*#{{1,6}}\s*{name}\b", rf"^\s*{name}\s*$"


# What a skills section can be called: the `skills` titles of setup-profile.mjs's
# RESUME_TITLES, which gives any other résumé's cv.md the heading "Skills". A
# Markdown résumé's cv.md is a copy and keeps the person's own.
# tests/test_resume_to_cv.py holds the two to one pattern.
_SKILLS_TITLES = (
    r"(?:(?:technical|core|key|professional|relevant|additional|computer|clinical|administrative|software|"
    r"transferable|job|special|soft|hard|other) )?(?:skills|competenc(?:y|ies)|proficiencies)|"
    r"skills? (?:summary|sets?)|summary of skills|areas of expertise|"
    r"(?:(?:technical|core|key) )?(?:expertise|strengths)|technologies")
# "Skills & Tools", "Skills (clinical)", "Skills Overview"
_SKILLS_LONGER = (r"skills(?:\s*[&/,+|(•·]|\s+(?:and|[–—-])\s|\s+(?:summary|sets?|overview|inventory|profile|"
                  r"matrix|highlights|snapshot|list|at a glance|by category)\W*$)")
# The headings a cv.md's skills section can have, the surest first; a second such
# section stays where it stands. Level 1 or 2 first, since a deeper one is usually a
# job's or a project's ("### Technologies" always is). Never just any heading that
# starts with "Skills", which can be a job title ("Skills Trainer"), nor a "Skills:"
# line with no #, which can label a line of a job.
_SKILLS_HEADS = (
    rf"^\s*#{{1,2}}\s*(?:skills\W*$|{_SKILLS_LONGER})",
    rf"^\s*#{{1,2}}\s+(?:{_SKILLS_TITLES})\W*$",
    r"^\s*#{3,6}\s*skills\W*$",
    rf"^\s*#{{3,6}}\s*{_SKILLS_LONGER}",
    r"^\s*skills\s*$",
)


# How a résumé writes a date of birth, an age and a marital status: the same
# patterns as setup-profile.mjs, which says what each is for.
# tests/test_resume_to_cv.py holds the two to one list of lines.
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]{0,6}"
_DAY = r"\d\d?(?:st|nd|rd|th)?"
_YEAR = r"(?:19[3-9]\d|200\d)"
_GAP = r"[\s.,/-]*"
_DATE = (r"(?:\d{1,4}(?:\s?[./-]\s?|\s)\d\d?(?:\s?[./-]\s?|\s)\d{2,4}|\d{8}|"
         rf"{_DAY}(?:\s+of)?{_GAP}{_MONTH}{_GAP}['’]?(?:\d{{4}}|\d\d)|\d{{4}}{_GAP}{_MONTH}{_GAP}{_DAY}|"
         rf"{_MONTH}{_GAP}{_DAY}[\s.,-]+(?:\d{{4}}|['’]\d\d))(?!\w)")
_PART_DATE = (rf"(?:{_YEAR}|\d\d?[./-](?:{_YEAR}|\d\d?)|{_MONTH}{_GAP}(?:{_YEAR}|{_DAY})|"
              rf"{_DAY}{_GAP}{_MONTH})(?!\w)")
_BIRTH = (r"(?:(?:(?:date|year)[\s-]+of[\s-]+birth|birth\s*(?:date|day|year)|d[./]?\s?o[./]?\s?b)\b|"
          r"(?:birth|born)(?=[\s*_]*:))"
          r"(?:\s*(?:[/&]|and)\s*(?:age|sex|gender|place(?:\s+of\s+birth)?)\b)?(?:\s*\([^()|]{0,30}\))?")
_BIRTH_AND_PLACE = r"(?:date\s*(?:[/&]|and)\s*place|place\s*(?:[/&]|and)\s*date)\s+of\s+birth"
_MARITAL = r"(?:mar(?:it|ti|iti)al|civil|family|relationship)\s+status"
_AGE = (r"(?:aged?[\s*_:=|–-]*(?:1[89]|[2-9]\d)(?:[\s-]*(?:years?|yrs?)(?:[\s-]*old)?)?|"
        r"(?:1[89]|[2-9]\d)[\s-]*(?:years?|yrs?)[\s-]*old)")
_BIRTH_VALUE = rf"(?:{_DATE}|{_PART_DATE})(?:\s+in\s+[^|;•·,\d]{{1,30}})?"
_BORN = rf"born(?:\s+(?:in|on))?[\s*_:-]*{_BIRTH_VALUE}"
_STATUS = (r"(?:single|separated|(?:(?:happily|newly|never)\s+)?(?:un-?)?married(?:\s+since\s+\d{4})?|"
           r"divorced|widow(?:ed|er)?|(?:civil|domestic)\s+partner(?:ship)?)\b"
           r"(?![\s,./&|;•·-]+(?:(?:and|or)\s+)?(?:single|married|divorced|widow|separated))")
_JOIN = r"[\s,./&+()*_–—-]+(?:(?:and|with)\s+)?"
_BESIDE = (rf"{_JOIN}(?:{_STATUS}|{_AGE}|{_BORN}|(?:(?:\d|no|one|two|three|four|five|six)\s+)?"
           r"(?:child(?:ren)?|kids?|sons?|daughters?)|\d\d(?:\s*(?:years?|yrs?))?)\b")
_START = r"(?:^|(?<=[|;•·,\t]))[ \xa0\u2000-\u200a>*_(–-]*"
_END = rf"(?:{_BESIDE})*[\s*_).]*(?=$|[|;•·,\t]|\s[^|;•·,:]{{1,30}}:)"
_FILL = r"[\s*_:.=|–—-]*"


def _labelled(label: str) -> str:
    return rf"(?:{_START}| ?\(| ?\b(?={label}[\s*_.]*:)){label}{_FILL}"


# A self-identification answer, a date of birth, an age, a marital status or
# pronouns above a Markdown résumé's first job (setup-profile.mjs takes them out of
# any other résumé's cv.md; a Markdown one's is a copy and keeps them). The fact
# bank is read by the model that scores the candidate (#165), and
# redact_profile_master keeps everything there but a bold-labelled bullet.
_SELF_ID_RE = re.compile("|".join((
    rf"{_labelled(_BIRTH)}(?:{_BIRTH_VALUE}{_END}|{_DATE}[*_).]*)",
    rf"{_START}{_BIRTH_AND_PLACE}{_FILL}(?:[^|;•·:\d]{{0,40}}[\s,])?{_DATE}",
    rf"{_labelled(_MARITAL)}{_STATUS}{_END}",
    _START + r"(?:gender(?: identity)?|sex|race(?:\s*(?:/|&|and)\s*ethnicity)?|ethnicity|(?:protected )?veteran status|"
    r"disability status|(?:preferred )?pronouns|(?:(?:protected )?veteran|disability)(?=[\s*_]*:[\s*_]*(?:yes|no|none|n/a|i)\b))"
    r"[\s*_.]*:(?:(?!,[\s*]*\w[\w /]*:)[^|;•·])*",
)), re.IGNORECASE)
_PRONOUNS_RE = re.compile(r" ?\(?\b(?:she|he|they)\s*/\s*(?:her|him|them)s?(?:\s*/\s*\w+)?\b\)?", re.IGNORECASE)
_PERSONAL_RE = re.compile("|".join((
    rf"{_START}(?:{_AGE}|{_BORN})\b{_END}",
    rf"(?:^|(?<=[|;•·]))[\s>*_(–-]*(?!(?:single|separated)\b(?!{_BESIDE})){_STATUS}{_END}(?=$|[|;•·,\t])",
    rf"{_START}(?:(?:[a-z]{{1,20}}\s*[/&]\s*)?{_MARITAL}[\s*_]*:[^|;•·,:\d]{{0,30}}(?!,)|status[\s*_]*:[\s*_]*{_STATUS}){_END}",
)), re.IGNORECASE)
_PERSONAL_HEADING_RE = re.compile("personal|contact|about|information|details", re.IGNORECASE)
_BESIDE_RE = re.compile(rf"{_START}(?:{_STATUS}|{_AGE}|{_BORN})\b{_END}", re.IGNORECASE)
_LABEL_LINE_RE = re.compile(
    rf"^([^\S\n]*[*_]*(?:{_BIRTH_AND_PLACE}|{_BIRTH}|{_MARITAL}|age|gender|sex))[ \t.:*_]*\n[\s:]*"
    rf"(?={_DATE}|(?:{_PART_DATE}|{_STATUS}|\d\d|(?:fe)?male)(?:{_BESIDE})*[^\S\n]*$)", re.IGNORECASE | re.MULTILINE)


def _without_self_id(text: str) -> str:
    """The top of a Markdown résumé, its title line first, without those answers, as
    setup-profile.mjs's withoutSelfId."""
    out, personal = [], True
    for i, line in enumerate(_LABEL_LINE_RE.sub(r"\1: ", text).split("\n")):
        if i and re.match(r"\s*#", line):
            personal = bool(_PERSONAL_HEADING_RE.search(line))
        rest = _PRONOUNS_RE.sub("", _SELF_ID_RE.sub("", line))
        if personal:
            rest = _PERSONAL_RE.sub("", rest)
        if rest != line:
            rest = _BESIDE_RE.sub("", _SELF_ID_RE.sub("", rest))
            rest = re.sub(r"([|;•·,])(?:\s*[|;•·,])+", r"\1", rest).strip(" \t\xa0|;•·,")
            rest = rest if re.search(r"[^\W_]", rest) else ""
        out.append(rest)
    return "\n".join(out)


def _cv_before_experience(cv_md: str, carried: tuple[tuple[int, int], ...], contact: set[str]) -> str:
    """What the cv.md holds above its first experience/projects marker that no other
    section of the seed carries: education or certifications listed first, an
    objective, a heading nobody expected. Left out are the title, the line of
    `contact` details, the `carried` sections (the Summary's and Skills' spans), what
    `_without_self_id` takes out and HTML comments, which are the person's notes to
    themselves."""
    m = _EXPERIENCE_MARKERS.search(cv_md)
    if not m:
        return ""                   # _cv_experience_body has the whole body
    skip = {i for span in carried for i in range(*span)}
    # Comments first, each leaving its line breaks: an answer inside one could take
    # its "-->" along, and the rest of the comment would be read as text.
    above = re.sub(r"(?s)<!--.*?-->", lambda c: "\n" * (len(c[0].splitlines()) - 1), cv_md[:m.start()])
    out = []
    for i, ln in enumerate(above.splitlines()):
        parts = re.split(r"[|·•]", re.sub(r"\[[^][]*\]\((?:https?://)?([^()]*)\)", r"\1", ln))
        if i not in skip and not (ln.strip() and contact.issuperset(p.strip() for p in parts)):
            out.append(ln)
    return _strip_h1(_without_self_id("\n".join(out).strip()))


def _cv_experience_body(cv_md: str) -> str:
    """Everything from the first experience/projects marker to the end of the
    cv.md, verbatim (metrics live in these bullets — they must never be trimmed).
    No marker → the whole body, so nothing is ever silently dropped."""
    m = _EXPERIENCE_MARKERS.search(cv_md)
    return (cv_md[m.start():] if m else cv_md).strip()


# profile.yml is user-editable, so a section can be mis-authored (a list/scalar
# where a mapping is expected) — these coercions keep render_profile_md rendering
# instead of crashing (its OSError-only callers wouldn't catch a TypeError).
def _dsect(profile: dict, key: str) -> dict:
    """A profile.yml sub-section as a dict — a missing or non-dict value → {}."""
    v = profile.get(key)
    return v if isinstance(v, dict) else {}


def _slist(v) -> list[str]:
    """A YAML value as a list of non-empty strings: a list stays; a scalar becomes
    a one-item list (so `superpowers: Full-stack` doesn't render per-character)."""
    items = v if isinstance(v, list) else [v]
    return [str(x).strip() for x in items if x is not None and str(x).strip()]


def target_roles(profile: dict) -> list[dict]:
    """The role families the candidate is targeting, in the order they named them,
    as `{"name", "fit"}` (fit "" when absent).

    `target_roles.archetypes` is the list to read: setup-profile.mjs writes one
    entry per role the user typed, verbatim, while `primary` is the same list
    truncated to two. career-ops' own example gives each entry a `fit` (primary =
    dream role, secondary = good fit, adjacent = stretch). A hand-written profile
    may list bare names, or only `primary`; both are read."""
    roles = _dsect(profile, "target_roles")
    out = []
    archetypes = roles.get("archetypes")
    for a in archetypes if isinstance(archetypes, list) else []:
        entry = a if isinstance(a, dict) else {"name": a}
        name = _slist(entry.get("name"))
        if name:
            out.append({"name": name[0], "fit": " ".join(_slist(entry.get("fit")))})
    return out or [{"name": n, "fit": ""} for n in _slist(roles.get("primary"))]


def _as_bool(v):
    """A YAML bool-ish value as True/False, or None when it's genuinely unknown.
    Tolerates a quoted "false"/"no" (which YAML leaves a truthy string) so a
    hand-edit can't invert a yes/no answer."""
    if isinstance(v, bool) or v is None:
        return v
    s = str(v).strip().lower()
    return False if s in ("false", "no", "none", "n", "0", "") else \
        True if s in ("true", "yes", "y", "1") else None


# The line the seed opens its Standing answers section with: instructions, not
# an answer, so an apply kit leaves it out when it lists them (apply_kit).
STANDING_ANSWERS_INTRO = "What applications keep asking — answer once here, reuse everywhere:"
# What the seed writes for a standing answer profile.yml does not hold: a
# prompt to fill it in, not an answer (an apply kit offers none of them).
_ASK_SPONSORSHIP = "(confirm sponsorship needs)"
_ASK_COMP = "(add a target range)"
_ASK_LOCATION = "(add this)"
STANDING_ANSWER_PROMPTS = frozenset({_ASK_SPONSORSHIP, _ASK_COMP, _ASK_LOCATION})


def _profile_standing_answers(profile: dict) -> list[str]:
    """The application form-answers, drawn from profile.yml. Each is a markdown
    bullet; a missing value degrades to a fill-in prompt rather than vanishing, so
    the agent always sees the full question set."""
    wa = _dsect(profile, "work_authorization")
    comp = _dsect(profile, "compensation")
    loc = _dsect(profile, "location")

    def _ask(v, prompt):   # every call site states its own fallback
        v = "" if v is None else str(v).strip()
        return v or prompt

    citizenship = _ask(wa.get("citizenship"), "")
    permit = _ask(wa.get("work_permit_type"), "")
    needs_sponsor = _as_bool(wa.get("requires_sponsorship"))
    sponsor = ("no sponsorship required" if needs_sponsor is False
               else "requires sponsorship" if needs_sponsor is True
               else _ask(loc.get("visa_status"), _ASK_SPONSORSHIP))
    work_auth = " ".join(p for p in (citizenship, permit) if p)
    work_auth = f"{work_auth} — {sponsor}" if work_auth else sponsor

    where = ", ".join(p for p in (_ask(loc.get("city"), ""), _ask(loc.get("state"), "")) if p)
    tz = _ask(loc.get("timezone"), "")
    flex = _ask(comp.get("location_flexibility") or loc.get("location_flexibility"), "")
    place = where + (f" ({tz})" if tz else "") + (f" — {flex}" if flex else "")

    comp_line = _ask(comp.get("target_range"), _ASK_COMP)
    if comp.get("minimum"):
        comp_line += f" (minimum {comp['minimum']})"

    return [
        f"- **Work authorization:** {work_auth}",
        f"- **Compensation target:** {comp_line}",
        f"- **Location:** {place or _ASK_LOCATION}",
        # Gender / race / veteran / disability are deliberately NOT written here.
        # This file is the browser agent's master AND, when it exists, the
        # authoritative candidate profile for evaluation (resolve_profile_md ->
        # eval_system_prompt) — so a value seeded here reaches the model that
        # SCORES the candidate, which is the one place a protected
        # characteristic must never appear. Setup no longer writes any into
        # profile.yml either, and the scrub removes a section an older setup
        # wrote (#227; see _batch_common.scrub_profile_yml_file). The agent is
        # told what to do at the form instead.
        "- **Self-identification (gender, race/ethnicity, veteran, disability):** "
        "decline or choose \u201cprefer not to answer\u201d wherever the form offers it. "
        "These are not recorded in this file on purpose. If a form REQUIRES a value, "
        "stop and record `handoff` \u2014 the person answers it themselves.",
    ]


def _strip_h1(text: str) -> str:
    """Drop a single leading `# …` title line from an embedded source, so folding
    it into PROFILE.md doesn't plant a competing top-level heading."""
    lines = text.strip().splitlines()
    if lines and lines[0].startswith("# "):   # text.strip() already dropped any indent
        lines = lines[1:]
    return "\n".join(lines).strip()


_HEADING_RE = re.compile(r"(?m)^(#{1,6})(\s)")


def _demote_headings(text: str, by: int = 2) -> str:
    """Push every markdown heading in an embedded block `by` levels deeper (capped
    at H6), so the source's `##` sections nest UNDER the PROFILE.md subsection
    they're folded into instead of colliding with PROFILE.md's own headings."""
    return _HEADING_RE.sub(lambda m: "#" * min(6, len(m.group(1)) + by) + m.group(2), text)


# _profile.md sections that duplicate what profile.yml already renders (targets /
# exit story / location / comp) or aren't résumé material (negotiation). Matched
# by lowercased H2 title; ANY other section — including a user's custom one — is
# kept, so section-selecting never silently drops customization.
_PROFILE_MD_DROP = frozenset((
    "your target roles", "your exit narrative", "your location policy",
    "your comp targets", "negotiation scripts",
))


def _select_profile_md(profile_md: str) -> str:
    """The positioning-relevant slice of _profile.md — every `##` section except
    the ones in _PROFILE_MD_DROP (and their subsections). Keeps the unique bits
    (adaptive framing, deal-breakers, portfolio) without the boilerplate."""
    out, dropping = [], False
    for ln in _strip_h1(profile_md).splitlines():
        m = re.match(r"^\s*##\s+(.*\S)", ln)
        if m:
            dropping = m.group(1).strip().lower() in _PROFILE_MD_DROP
        if not dropping:
            out.append(ln)
    return "\n".join(out).strip()


def render_profile_md(*, cv_md: str = "", profile: dict | None = None,
                      article_digest: str = "", profile_md: str = "") -> str:
    """Assemble the seed for the living PROFILE.md from the grounded career-ops
    sources — cv.md (experience/skills), profile.yml (identity/standing answers),
    article-digest.md (hero metrics/proof points), _profile.md (positioning).
    Pure and defensive: any missing source degrades to a labelled scaffold so the
    agent always gets every section. All source text is embedded VERBATIM — the
    seed never trims a metric or a [TODO: confirm] flag."""
    profile = profile or {}
    cand = _dsect(profile, "candidate")
    narr = _dsect(profile, "narrative")
    targets = [r["name"] for r in target_roles(profile)]

    contact = " · ".join(str(v).strip() for v in (
        cand.get("email"), cand.get("phone"), cand.get("location"),
        cand.get("linkedin"), cand.get("github")) if v)
    superpowers = _slist(narr.get("superpowers"))
    cv_lines = cv_md.splitlines()
    summary_at = _cv_section_span(cv_lines, _summary_heads("Professional Summary"))
    if not _cv_section_body(cv_lines, summary_at):
        summary_at = _cv_section_span(cv_lines, _summary_heads("Summary"))
    summary = _cv_section_body(cv_lines, summary_at)
    skills_at = _cv_section_span(cv_lines, _SKILLS_HEADS)
    skills = _cv_section_body(cv_lines, skills_at)
    experience = "\n\n".join(filter(None, (
        _cv_before_experience(cv_md, (summary_at, skills_at), {str(v).strip() for v in cand.values()}),
        _cv_experience_body(cv_md))))
    # Fold the two extra sources verbatim, but nest their headings (demote) and
    # drop _profile.md's sections that just duplicate profile.yml (section-select).
    positioning_ctx = _demote_headings(_select_profile_md(profile_md))
    proof_points = _demote_headings(_strip_h1(article_digest))

    lines = [
        f"# {cand.get('full_name') or '(your name)'} — candidate profile",
        "",
        "This is your **living master**: the single source of truth the browser",
        "agent qualifies roles and tailors résumés against. It was seeded from your",
        "résumé and onboarding answers; grow it as you go (see the last section).",
        "",
        "## Identity & contact",
        f"- **Name:** {cand.get('full_name') or '(add your name)'}",
        f"- **Contact:** {contact or '(add email · phone · location · links)'}",
        "",
        "## Positioning",
        f"- **Headline:** {narr.get('headline') or '(one line: who you are, what you build)'}",
        f"- **Exit story / motivation:** {narr.get('exit_story') or '(why you are looking)'}",
        f"- **Target roles:** {', '.join(targets) if targets else '(your primary role families)'}",
        "- **Superpowers:** " + ("; ".join(superpowers) if superpowers
                                  else "(what you do better than other candidates)"),
        *(["", "**From your résumé:**", "", summary] if summary else []),
        *(["", "**Targeting & positioning context (from _profile.md):**", "", positioning_ctx]
          if positioning_ctx else []),
        "",
        f"## {EVIDENCE_HEADINGS[0]}",   # redact_profile_master keeps the pre-#216 rule here
        "Your experience and projects, with the numbers that carry them. **Metrics",
        "are load-bearing — copy them into every résumé verbatim and never trim",
        "them.** Add framing variants (the same win, phrased for different job",
        "families) here as you learn what lands.",
        "",
        experience or "_(seed this from your résumé: one block per role/project, "
                      "each bullet keeping its concrete, quantified result.)_",
        *(["", "### Proof points & hero metrics (from article-digest.md)",
           "Keep any `[TODO: confirm]` figures flagged until you re-verify them.",
           "", proof_points] if proof_points else []),
        "",
        f"## {EVIDENCE_HEADINGS[1]}",
        "Rate each skill by honesty tier — **Strong** (current, lead with it) · "
        "**Solid** · **Lighter / older** (don't over-claim) · **Coursework only** · "
        "**Gated** (surface only for the roles that ask). Only add a skill to a "
        "résumé that is Solid+ here; the tier is the add/remove rule.",
        "",
        skills or "_(seed this from your résumé's Skills section, then tier each one.)_",
        "",
        f"## {STANDING_ANSWERS_HEADING}",   # redact_profile_master value-scans this section
        STANDING_ANSWERS_INTRO,
        "",
        *_profile_standing_answers(profile),
        "",
        "## Tailoring rules",
        "- Pick the résumé base that matches the role family; lead with what the JD asks for.",
        "- Add or remove skills to mirror the JD — but only ones grounded in the inventory above.",
        "- Keep every quantified result. A specific number beats a vaguer 'tailored' line.",
        "- Fill the page: aim for a full one-pager, not a short one (details in the résumé kit).",
        "",
        "## How this profile grows",
        "Treat this file as append-only memory. When you learn a new fact, get a",
        "new metric, or answer an application question that isn't here yet, write it",
        "back into the matching section above — so every future run starts smarter.",
        "",
    ]
    return "\n".join(lines)


def _career_ops_dir(career_ops=None) -> Path:
    """The career-ops tree: an explicit path, else CAREER_OPS_PATH as every
    other reader resolves it (a relative one from the repo root, never from
    where the command was started, #279), else the bundled ./career-ops. One
    resolver shared by run(), main(), and the profile seed so they can never
    read from different trees."""
    return Path(career_ops) if career_ops else career_ops_dir()


def _read_or_empty(path) -> str:
    """read_text, but also swallow a non-FileNotFound OSError (an unreadable or
    directory path) and a non-UTF-8 body, so best-effort seeding degrades to a
    scaffold, never a crash. UnicodeDecodeError is a ValueError, not an OSError,
    so it used to escape this on the one input a user is most likely to have
    hand-edited in the wrong encoding."""
    try:
        return read_text(path)
    except (OSError, UnicodeDecodeError):
        return ""


def _parse_yaml_or_empty(text: str) -> dict:
    """YAML text as a dict; malformed YAML or a non-mapping document → {}.

    ValueError too: PyYAML raises a plain one, not a YAMLError, for a value
    shaped like a date that is not one (`2026-02-30`), and the evaluation prompt
    builder parses profile.yml through here, so a hand-edited typo must not stop
    every evaluation."""
    try:
        data = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_yaml_or_empty(path) -> dict:
    """Parse a YAML file to a dict, tolerating a missing/unreadable file or
    malformed YAML (all of which just mean "no profile data yet")."""
    return _parse_yaml_or_empty(_read_or_empty(path))


def _load_profile_sources(career_ops=None) -> dict:
    """Read the seed inputs for render_profile_md from a career-ops tree — the four
    grounded sources: cv.md, config/profile.yml, article-digest.md (hero metrics /
    proof points), modes/_profile.md (positioning). Best-effort — missing/unreadable
    files yield empty inputs and render_profile_md falls back to its scaffold."""
    co = _career_ops_dir(career_ops)
    return {"cv_md": _read_or_empty(co / "cv.md"),
            "profile": _load_yaml_or_empty(co / "config" / "profile.yml"),
            "article_digest": _read_or_empty(co / "article-digest.md"),
            "profile_md": _read_or_empty(co / "modes" / "_profile.md")}


# ── CLI ────────────────────────────────────────────────────────────────────────
def default_out_dir() -> Path:
    """Where the work-order lands when no out_dir is given: HANDOFF_OUT_DIR,
    else output/handoff. The env exists so the files land somewhere the user's
    browser agent can actually reach (e.g. the folder a desktop-agent session
    is connected to). One resolver shared by run(), the CLI, orchestrate, and
    the UI endpoints, so they can never write/read different places."""
    env = (os.environ.get("HANDOFF_OUT_DIR") or "").strip()
    return Path(env) if env else ROOT / "output" / "handoff"


# The PROFILE.md seeds setup wrote from NO sources before #283 — the two
# no-source renders that ever reached disk, oldest first — as the sha256 of the
# text normalized as in is_unfilled_seed. Frozen: bootstrap no longer writes a
# no-source render, so no later one can join them.
_UNFILLED_SEED_SHA256 = frozenset({
    "19a1da48a0f6a5fe66ee778b4a17cebd0aa58abec5a9124132c973a6f85d5520",  # 2026-07-08 (#90)
    "ff16da99c576cc306ac71f77ffe2af50a1d327bd8a4d71e00abbecbf887c75de",  # 2026-09-10 (#175)
})


# Beside PROFILE.md: the fingerprint of the seed bootstrap last wrote there. A
# PROFILE.md still matching it is one nobody has edited, so it follows the CV
# and profile it was built from; any edit, by the person or the agent, makes it
# theirs for good. A PROFILE.md with no fingerprint is never rebuilt.
HANDOFF_PROFILE_SEED_MARK = ".profile-seed.sha256"


def _seed_digest(text: str) -> str:
    """sha256 of the text with each line's trailing whitespace and the ends dropped."""
    norm = "\n".join(line.rstrip() for line in (text or "").lstrip("\ufeff").strip().splitlines())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def is_unfilled_seed(text: str) -> bool:
    """True when `text` is a PROFILE.md seeded from no sources and never touched
    since: today's no-source render, or one setup wrote before #283. Matched on
    the WHOLE text, which is what makes replacing one safe — any edit, the agent
    appending one fact, makes it the person's file."""
    if not (text or "").strip():
        return False
    digest = _seed_digest(text)
    return digest in _UNFILLED_SEED_SHA256 or digest == _seed_digest(render_profile_md())


def read_profile_master(path) -> str:
    """A PROFILE.md's text, or "" when it is missing, blank or an untouched
    no-source seed (#283), so no reader can take the seed for a profile — or
    when it can't be read, which is said once, since a hand-edited profile the
    pipeline silently ignored would look like it was being used. RAW: anything a
    model will see goes through `_batch_common.profile_master_for_prompt`,
    which redacts it (tests/test_batch_common.py::TestNoUnredactedProfileReads)."""
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as e:
        if str(path) not in _UNREADABLE_WARNED:
            _UNREADABLE_WARNED.add(str(path))
            print(f"[profile] could not read {path} ({type(e).__name__}); using the CV and "
                  "profile instead")
        return ""
    return "" if is_unfilled_seed(text) else text


_UNREADABLE_WARNED: set[str] = set()


def resolve_profile_md(career_ops=None, out_dir=None) -> str:
    """The living PROFILE.md that drives evaluation (Commit 4), or "" when none
    exists. Resolution order:

      1. the handoff dir — HANDOFF_OUT_DIR (or an explicit out_dir), where the
         browser agent grows PROFILE.md and the résumé builder already reads it;
      2. career-ops/PROFILE.md — the target a later commit decodes the cloud
         PROFILE secret into, so the cloud evaluator sees the same master;
      3. "" — the caller (build_system_prompt) then falls back to the cv.md /
         profile.yml / _profile.md / article-digest.md seed fragments.

    A missing, blank or unreadable file — or an untouched no-source seed, which
    used to win here in either place (#283; the career-ops copy may be one the
    wizard uploaded as PROFILE_MASTER_B64) — degrades to the next source
    (`read_profile_master`)."""
    for base in (Path(out_dir or default_out_dir()), _career_ops_dir(career_ops)):
        if master := read_profile_master(base / HANDOFF_PROFILE):
            return master
    return ""


def bootstrap_handoff_dir(out_dir, *, career_ops=None, policy: str | None = None) -> Path:
    """Ensure the handoff directory exists and carries the standing files the
    browser agent needs. Two rules, because the files have two owners:

    - HANDOFF-README.md and RESUME-RUNBOOK.md are OURS — instructions rendered
      from this module's constants — and are REWRITTEN on every bootstrap
      (atomic write). Seeding them only when missing meant a submit-policy
      change, or any wording fix, never reached a folder that already existed,
      which is every folder after the first run; the README states the active
      policy, so a stale copy would tell the agent to click Submit under a
      policy that says stop.
    - PROFILE.md is seeded from career-ops and grown by the agent. It is seeded
      only once career-ops has something to seed it from: setup runs this
      before the Setup wizard writes the CV, and the page of placeholders it
      used to write then won every reader over the real CV (#283). Until anyone
      edits it, it is still the seed: rebuilt when the CV or profile changes
      (HANDOFF_PROFILE_SEED_MARK), as is an untouched blank one from before
      #283 (`is_unfilled_seed`). Once edited it is never clobbered.

    Idempotent, so it's safe to call on every run / at setup / when the UI sets
    the path. career-ops is read only when PROFILE.md actually needs seeding.
    Returns the README path."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with _BOOTSTRAP_LOCK:
        _seed_profile(out_dir, career_ops)
    seeded = bool(read_profile_master(out_dir / HANDOFF_PROFILE))
    readme = out_dir / HANDOFF_README
    atomic_write_text(readme, render_handoff_readme(policy=policy, profile_seeded=seeded))
    atomic_write_text(out_dir / HANDOFF_RESUME_RUNBOOK, render_resume_runbook(profile_seeded=seeded))
    return readme


# One bootstrap at a time per process: the wizard's Save and a handoff build can
# run together in the UI, and two interleaved seed writes could leave a profile
# built from the old CV beside the new one's fingerprint — never followed again.
_BOOTSTRAP_LOCK = threading.Lock()


def _seed_plan(out_dir: Path, career_ops) -> tuple[bool, str, str | None]:
    """(whether PROFILE.md exists, its text, the seed bootstrap would write over
    it — or None to leave it), read and nothing written. The one decision
    behind _seed_profile and profile_master_after_bootstrap."""
    profile, mark = out_dir / HANDOFF_PROFILE, out_dir / HANDOFF_PROFILE_SEED_MARK
    existed = profile.exists()
    before = _read_or_empty(profile) if existed else ""
    blank = existed and is_unfilled_seed(before)
    untouched = existed and before and _seed_digest(before) == _read_or_empty(mark)
    if existed and not (blank or untouched):
        return existed, before, None
    seed = render_profile_md(**_load_profile_sources(career_ops))
    if is_unfilled_seed(seed) or _seed_digest(seed) == _seed_digest(before):
        return existed, before, None
    return existed, before, seed


def profile_master_after_bootstrap(out_dir=None, *, career_ops=None) -> str:
    """What `read_profile_master` would return for the handoff folder's
    PROFILE.md once bootstrap_handoff_dir had run, without running it: the file
    as it is, or the seed bootstrap would write in its place (none yet, an
    untouched blank one, or an unedited seed whose CV has changed). For a
    reader that must not write — an apply kit's page, which shows the standing
    answers before any build has seeded the folder. RAW, like
    read_profile_master: anything shown goes through redact_profile_master."""
    _, before, seed = _seed_plan(Path(out_dir or default_out_dir()), career_ops)
    text = (before if seed is None else seed).strip()
    return "" if is_unfilled_seed(text) else text


def _seed_profile(out_dir: Path, career_ops) -> None:
    """Write, replace or leave PROFILE.md (see bootstrap_handoff_dir)."""
    profile, mark = out_dir / HANDOFF_PROFILE, out_dir / HANDOFF_PROFILE_SEED_MARK
    existed, before, seed = _seed_plan(out_dir, career_ops)
    if seed is None:
        return
    # Read again just before the swap: the agent may have written to the file
    # while the new seed was rendered, and then it is theirs.
    unchanged = (_read_or_empty(profile) == before) if existed else not profile.exists()
    if not unchanged:
        return
    blank = existed and is_unfilled_seed(before)
    atomic_write_text(profile, seed)
    try:
        atomic_write_text(mark, _seed_digest(seed))
    except OSError as e:
        # Without a fingerprint the file reads as edited, so it is never rebuilt
        # rather than rebuilt over someone's changes.
        mark.unlink(missing_ok=True)
        print(f"[handoff] could not record {HANDOFF_PROFILE}'s fingerprint ({e}); it won't "
              "follow résumé changes until it is seeded again")
    if blank:
        print(f"[handoff] replaced the blank {HANDOFF_PROFILE} setup seeded with one "
              "built from your résumé and profile (#283)")
    elif existed:
        print(f"[handoff] rebuilt {HANDOFF_PROFILE} from your current résumé and "
              "profile (nobody had edited it since it was seeded)")


def _writeback_contract(work_order: Path) -> str:
    """The closing paragraph every agent prompt ends with: where to record the
    outcome and the status vocabulary (rendered from WRITEBACK_STATUSES so the
    prompts can't drift from what load_writeback parses)."""
    statuses = "; ".join(f'"{token}" — {gloss}' for token, gloss in WRITEBACK_STATUSES)
    return (
        f"Record each outcome in {work_order} by setting that row's \"status\" "
        f"field: {statuses}. The pipeline folds these statuses into its tracker "
        f"on the next run, so recorded roles never reappear — except \"{READY_STATUS}\", "
        "which comes back at the top until the candidate clicks Submit and \"applied\" "
        f"is recorded. \"claimed\" is the other exception: {_CLAIM_EXPIRY_NOTE}."
    )


def _default_resume_line(default_resume: Path | None = None, *, profile_seeded: bool = True) -> str:
    """What the agent uploads when a row has no tailored résumé — `default_resume`,
    else this copy's (`resume_text.upload_resume_path`, which sends a Markdown
    résumé to the PDF rendered from it rather than to a .md no form accepts).
    Named by path: "apply with your default resume" left the agent to guess
    which file that was."""
    default_resume = default_resume or upload_resume_path(os.environ.get("RESUME_PATH", ""), ROOT)
    if default_resume:
        return (f"upload the candidate's default résumé, {Path(default_resume).resolve()}, "
                "or tailor one against the candidate profile")
    if not profile_seeded:
        return ("there is no résumé file on disk to upload and no candidate profile yet — "
                "use the résumé already saved on the job site, or record `handoff`")
    return ("there is no résumé file on disk to upload — tailor one against the "
            "candidate profile, or use the résumé already saved on the job site")


def _profile_not_seeded(profile: Path) -> str:
    """"" when the living master is there to work from, else what a prompt says
    instead of naming it (#283). Missing, or still the blank seed (where the
    bootstrap that would replace it could not run): an agent sent to either
    writes to it, and that file would then outrank the CV for every reader."""
    if read_profile_master(profile):
        return ""
    return (f"{profile} isn't seeded yet — it appears once the Setup wizard has "
            "the résumé — so work from the résumé and don't create or edit that file")


def _tailoring_preferences_line(career_ops=None) -> str:
    """" Follow … <path> …" when the candidate has written résumé-tailoring
    preferences (career-ops/config/tailoring.md), else "". The browser agent is
    a tailor too, for every row it tailors itself, so it reads the same file the
    build-from-profile tailor does; named by path rather than pasted, since the
    candidate may edit it between sessions."""
    from pipeline.tailoring_guidance import written_guidance_path

    path = written_guidance_path(_career_ops_dir(career_ops))
    if path is None:
        return ""
    return (f" Whenever you tailor a résumé, follow the candidate's own tailoring "
            f"preferences in {path}, within the candidate profile — they "
            "never license claiming anything it does not show.")


def kickoff_prompt(work_order: Path, board: str = "", *, policy: str | None = None,
                   default_resume: Path | None = None, career_ops=None) -> str:
    """The paste-ready batch prompt for a browser agent working ONE site's
    session — names that session's work-order file (+ its .md sibling), states
    the submit policy, names the résumé to upload when a row has no tailored
    one (`default_resume`, this copy's when None — `_default_resume_line`), and
    gives the writeback contract; deliberately names no specific agent (this
    template ships to users of any of them)."""
    # RESOLVED, not just Path()-normalized: every path below derives from this
    # one, and a relative work-order re-resolves against the AGENT's cwd. With
    # several copies of this repo on one machine that is a silent, plausible
    # failure rather than an error — the agent finds another copy's
    # bootstrapped-but-empty output/handoff/, correctly reports "nothing to
    # work", and suggests a sensible remedy. Nothing in that output looks
    # wrong. run() already passes absolute paths; this makes a hand-rolled
    # caller as safe as the UI's button.
    work_order = Path(work_order).resolve()
    site = _site_prefix(board)
    profile = work_order.parent / HANDOFF_PROFILE
    missing = _profile_not_seeded(profile)
    qualify = (f"Qualify and tailor every role against the candidate's résumé: {missing}."
               if missing else
               f"Qualify and tailor every role against the candidate profile at {profile}.")
    return (
        f"Work the {site}job-application work-order at:\n"
        f"  {work_order}\n"
        f"  (human-readable copy: {work_order.with_suffix('.md')})\n\n"
        f"{qualify}{_tailoring_preferences_line(career_ops)}\n\n"
        f"{policy_line(policy)}\n\n"
        f"Rows already carrying status \"{READY_STATUS}\" are forms filled on a previous "
        "session and waiting on the candidate — leave them for the candidate unless the "
        "posting has changed.\n\n"
        "Go top to bottom. For each row: open its url, judge fit from the live "
        "posting (the score only sets reading order), tailor the resume "
        "(a non-empty resume_pdf is pre-tailored), "
        "fill the application through the browser, and submit or stop per the "
        "policy above (easy_apply marks a board-hosted one-click application).\n\n"
        f"For a row whose resume_pdf is empty, "
        f"{_default_resume_line(default_resume, profile_seeded=not missing)}.\n\n"
        + _writeback_contract(work_order)
    )


def session_summaries(out_dir, *, career_ops=None) -> list[dict]:
    """Enumerate the per-site sessions written to out_dir: one dict per
    next-roles-<site>.jsonl that still has work in it, carrying its board, human
    label, file path, `fresh` (rows with an empty status) and `ready` (rows
    pre-filled ready-to-submit — waiting on the person, not the agent) counts,
    and a paste-ready kickoff prompt. A file whose every row is recorded (fresh
    and ready both 0) is not a session. The UI reads results from this so the
    filename→session mapping lives in one place (not re-derived at each consumer)."""
    out: list[dict] = []
    for wo in _work_order_jsonls(out_dir, include_legacy=False):
        statuses = [str(o.get("status") or "").strip().lower() for o in _iter_jsonl(wo)]
        fresh = sum(1 for s in statuses if not s)
        ready = sum(1 for s in statuses if _STATUS_ALIASES.get(s, s) == READY_STATUS)
        if not fresh and not ready:
            continue
        if _written_before(wo):
            continue
        board = _board_from_filename(wo.name)
        out.append({
            "board": board,
            "label": _board_label(board),
            "work_order": str(wo),
            "fresh": fresh,
            "ready": ready,
            "kickoff": kickoff_prompt(wo, board=board, career_ops=career_ops),
        })
    return out


# The per-role prompt's opening instruction, by policy.
_LEAD_STOP = ("Prepare this application through the browser and stop before "
              f"Submit; record `{READY_STATUS}`.")
# An out-of-area role is not a form to fill and hold — it is blocked on a
# question only the candidate can answer ("can you work in Chicago?"), which is
# what `handoff` means. `ready-to-submit` would have been worse than doing
# nothing: that status is RE-EMITTED at the top of every later work-order under
# "form filled — click Submit", so telling the agent to record it would invert
# the demotion on the next run.
_LEAD_OUT_OF_AREA = ("Do NOT prepare or submit this application. It needs someone on "
                     "site somewhere the candidate has not said they can work, so it is "
                     "blocked on them, not on you: record `handoff` and move on.")
_LEAD_SUBMIT = "Apply to this role through the browser, then record the outcome."


def _role_prompt_lead(policy: str) -> tuple[str, str]:
    """(first line, fallback-row status) for the per-role prompt. The agent
    submits — and the fallback row says `applied` — only under submit-all."""
    return (_LEAD_SUBMIT, "applied") if policy == "submit-all" else (_LEAD_STOP, READY_STATUS)


def role_prompt(company: str, role: str, url: str, *,
                report: Path | None = None,
                profile: Path | None = None,
                resume: Path | None = None,
                cover: Path | None = None,
                default_resume: Path | None = None,
                policy: str | None = None,
                area: str = "",
                found_at: str = "",
                career_ops=None) -> str:
    """The paste-ready prompt for handing ONE role to a browser agent. The
    caller (the UI route) gathers the facts/paths; this module renders them so
    the writeback contract and the appended-row schema — which must mirror the
    keys load_writeback() reads — live beside their parser. The first line and
    the fallback row's status follow the submit policy: the fallback says
    `applied` only for a role the agent is told to submit. A posting only the
    person may apply to (`by_hand`) is a ValueError, never a prompt: for a role
    found on such a site `url` is the employer's own posting, and `found_at`
    the one it was found at.

    `default_resume` is the file to upload when `resume` (a tailored copy) is
    None, this copy's when not given — as in the kickoff prompt. `resume` and
    `cover` are THIS posting's tailored résumé and cover letter, from its apply
    kit (apply_kit.current_files), when it has current ones.

    `area` is the #180 out-of-area label when the role needs a body somewhere the
    candidate has not said they can work. It is stated here because this is the
    one path that dispatches an agent at a SINGLE role — the work-order's ranking
    never runs, so the demotion that protects every other surface cannot."""
    if why := by_hand(url):
        raise ValueError(why)
    policy = _resolve_policy(policy)
    # An out-of-area role is never auto-submitted, whatever the policy says:
    # otherwise line 1 reads "apply and record applied" while the paragraph below
    # reads "confirm with them before applying", and the agent has to pick — with
    # the fallback row pre-set to `applied`, which is the wrong one.
    # Demote-not-drop means the person still decides; it cannot mean the agent
    # submits an application to a city they cannot work in first.
    lead, fallback_status = ((_LEAD_OUT_OF_AREA, "handoff") if area
                             else _role_prompt_lead(policy))
    # The role's writeback target — and its living profile — live in the same
    # handoff dir as its own site's session file.
    out_dir = default_out_dir()
    work_order = work_order_paths(out_dir, board_of(url))[0]
    profile = profile or out_dir / HANDOFF_PROFILE
    lines = [
        lead,
        policy_line(policy),
        "",
        f"Company: {company}",
        f"Role: {role}",
        f"Posting: {url}",
    ]
    if area:
        lines.append(
            f"{OUT_OF_AREA_TAG}: {area} — this role needs someone on site somewhere "
            "the candidate has not said they can work, so it is blocked on them "
            "whatever the submit policy above says. Do not assume the posting "
            "will go remote."
        )
    if report:
        lines.append(f"Evaluation report: {report}")
    missing = _profile_not_seeded(profile)
    lines.append((f"Candidate profile: {missing}." if missing else
                  f"Candidate profile (qualify + tailor against it): {profile}")
                 + _tailoring_preferences_line(career_ops))
    if resume:
        lines.append(f"Tailored resume: {resume}")
    else:
        lines.append("Resume: no tailored copy cached — "
                     f"{_default_resume_line(default_resume, profile_seeded=not missing)}.")
    if cover:
        lines.append(f"Cover letter (use it where the form asks for one): {cover}")
    fallback_row = json.dumps({
        "company": company, "role": role, "url": url, "status": fallback_status,
        **({"found_as": _found_as(found_at)} if found_at else {}),
    }, ensure_ascii=False)
    lines += [
        "",
        _writeback_contract(work_order),
        # By posting: another opening with the same title may be listed there.
        f"If no row there has this posting's URL, append a JSON line: {fallback_row}",
    ]
    return "\n".join(lines)


def _shared_before(names, before: dict[str, list[TrackedRole]]) -> dict[str, list[tuple[str, str]]]:
    """The roles an older ledger could not tell apart: for each key in
    `before` (load_tracker's: each key an entry was stored under before
    IDENTITY_RULE 2, with those entries) that two or more roles shared under
    that version's key (_old_role_key) and no longer share, {old key:
    [(company, role), one per current key]} — the roles in `names`, the
    queue's and the tracker's, and the entry's own. One entry stood for them
    all: the work-order offered one of them and hid the rest, the outcome was
    written onto whichever such tracker row came last, and a pre-fill put on
    whichever such queue row ranked first."""
    groups: dict[str, dict[str, tuple[str, str]]] = {}
    recorded = [(t.company, t.role) for entries in before.values() for t in entries]
    for company, role in [*recorded, *names]:
        if (old := _old_role_key(company, role)) in before:
            groups.setdefault(old, {}).setdefault(role_key(company, role), (company, role))
    return {old: list(roles.values()) for old, roles in groups.items() if len(roles) > 1}


def _say_shared(shared: dict[str, list[tuple[str, str]]], tracked: list[TrackedRole],
                applications_md: Path) -> None:
    """Name each group _shared_before found, with what the ledger records for
    each role and what applications.md says as the run starts, since either
    may be another's: the roles with nothing recorded come back as fresh
    rows."""
    recorded = {t.key: t.status for t in tracked}
    rows = _data.parse_applications(applications_md) if applications_md.exists() else []
    cells = {role_key(r["company"], r["role"]): r.get("status_canonical", "") for r in rows}
    for group in shared.values():
        said = []
        for company, role in group:
            key = role_key(company, role)
            parts = [f"recorded {recorded[key]}" if key in recorded else "nothing recorded",
                     f"applications.md {cells[key]}" if key in cells else ""]
            said.append(f"{company} - {role} ({', '.join(p for p in parts if p)})")
        print("[handoff] before this update these roles shared one key in the hand-off's "
              "record, so one outcome stood for them all and may have been written onto "
              f"another's row: {'; '.join(said)}. A role with nothing recorded is offered "
              "again; if it was already applied to or skipped, or an applications.md status "
              "here belongs to another role, set it on the board.")


def _employer_links(co: Path, theirs: list[QueueRole], tracked: list[TrackedRole],
                    written: list[TrackedRole], *, forms: set[tuple[str, str]], others: list[QueueRole],
                    never, limit: int | None) -> dict[tuple[str, str], str]:
    """{_opening: the employer's own posting} for the roles an agent can be
    given there (apply_mode.agent_link). The best EMPLOYER_LOOKUPS an agent
    could still apply to that no kit has a recent answer for are looked up (or
    `limit`, when that is more), no AI, so each build gets further down the list.
    A form already filled comes back at the link it was filled at (`tracked`,
    `written`), unless no agent is given that one either (by_hand). One posting
    is given once, however many boards it was found on, and never when it is a
    role of its own on the board, in the ledger or in `others`: a second
    application is the worse mistake. Its link is then "", so `run` can name it."""
    from pipeline import apply_mode, employer_posting, search_config
    from pipeline.career_ops_map import areas
    from pipeline.role_select import ApplyJob

    filled = {_opening(t): t.employer_url for t in [*tracked, *written]
              if t.status == READY_STATUS and t.employer_url}
    items = build_work_order(theirs, tracked, forms=forms)
    links = {_opening(i): at for i in items if (at := filled.get(_opening(i))) and not by_hand(at)}
    fresh = [i for i in items if not i.resume_from and not i.area and _found_as(i.url)]
    # Numbered by place, since a scored export's rows may have no number.
    jobs = [ApplyJob(num=str(n), company=i.company, role=i.role, url=i.url, score=i.score,
                     report_path=i.report, report_num=i.report_num) for n, i in enumerate(fresh)]
    unasked = [j for j in jobs if not employer_posting.saved(co, j, days=employer_posting.FRESH_DAYS)]
    best = unasked[:max(EMPLOYER_LOOKUPS, limit or 0)]
    if best:
        print(f"[handoff] looking for the employer's own posting of {len(best)} role(s) on {BY_HAND_NAMES}, best "
              f"first" + (f"; {len(unasked) - len(best)} more wait for the next build" if len(unasked) > len(best) else ""))
        try:
            passes = [p for p in search_config.load_search_config().get("searches") or []
                      if isinstance(p, dict)]
            employer_posting.find(co, best, areas(passes))
        except Exception as e:           # what no kit has stays the person's; the build goes on
            print(f"[handoff] the employers could not be asked ({type(e).__name__}: {e})")
    applications = co / "data" / "applications.md"
    rows = _data.parse_applications(applications) if applications.exists() else []
    taken = {_data._posting(u) for u in [*(_data._row_url(r) for r in rows), *(q.url for q in others),
                                         *(t.url for t in tracked), *(t.employer_url for t in tracked)]}
    for item, job in zip(fresh, jobs):
        link = apply_mode.agent_link(co, job, never)
        if link and not by_hand(link):
            links[_opening(item)] = "" if _data._posting(link) in taken else link
            taken.add(_data._posting(link))
    return links


def run(
    *,
    queue_path: Path | None = None,
    job_log: Path | None = None,
    tracker: Path | None = None,
    out_dir: Path | None = None,
    board: str = "both",
    limit: int | None = None,
    tailor: bool = False,
    tailor_min_score: float | None = None,
    career_ops: Path | None = None,
    workers: int | None = None,
    now: datetime | None = None,
) -> int:
    """Reconcile then build: read queue + JOB_LOG + tracker, write the updated
    tracker and the work-order (jsonl + md). Re-runnable; idempotent given the
    same inputs. This is the programmatic entry point orchestrate calls; main()
    is its argparse wrapper. `now` is the run's one clock — the time claims are
    stamped with and aged against (_expire_stale_claims); tests pass it."""
    now = _utc_now(now)
    queue_path = Path(queue_path) if queue_path else ROOT / "output" / "evaluated-roles-by-score.jsonl"
    out_dir = Path(out_dir) if out_dir else default_out_dir()
    try:
        # Seed the agent README + PROFILE.md (from the SAME career-ops tree the
        # rest of run() reads), even on a no-queue run.
        bootstrap_handoff_dir(out_dir, career_ops=career_ops)
    except OSError as e:
        # Best-effort: a misconfigured/unwritable HANDOFF_OUT_DIR must not crash a
        # no-queue run (a real work-order write below surfaces the failure loudly).
        print(f"[handoff] could not prepare {out_dir} ({e})")
    # A Markdown résumé's upload PDF, re-rendered if resume.md changed since —
    # the kickoff prompt below names it as the file to attach.
    from pipeline.resume_markdown import ensure_base_pdf
    from pipeline.resume_text import resolve_resume_path
    if warning := ensure_base_pdf(ROOT, resolve_resume_path(os.environ.get("RESUME_PATH", ""), ROOT)):
        print(f"[handoff] {warning}")
    co = _career_ops_dir(career_ops)
    if job_log is None:
        env_log = (os.environ.get("HANDOFF_JOB_LOG") or "").strip()
        job_log = Path(env_log) if env_log else None

    # Queue source: the scored-export jsonl when present (an optional
    # out-of-band artifact), else the tracker itself — applications.md is what
    # every --evaluate-batch run writes, so a fresh install works end to end.
    from_export = queue_path.exists()
    if from_export:
        queue = load_queue(queue_path)
    else:
        queue = load_queue_from_tracker(co)
        # Roles it could offer with none left open is a build with nothing to
        # offer, not an error: stopping here left the last work-orders on disk,
        # still offering a role since marked Applied on the board.
        if not queue and not any(
                r.get("score_value") is not None and r.get("posting_url")
                for r in _data.parse_applications(co / "data" / "applications.md")):
            print(f"[handoff] no queue: neither {queue_path} nor "
                  f"{co / 'data' / 'applications.md'} has scored roles")
            return 1
        print(f"[handoff] queue source: {co / 'data' / 'applications.md'} "
              f"(no scored-export jsonl at {queue_path})")

    # Out of the queue altogether, a filled form included: never means never.
    never = never_apply.listed()
    offered = [q for q in queue if not never_apply.matches(q.company, never)]
    if len(offered) < len(queue):
        print(f"[handoff] left out {len(queue) - len(offered)} role(s) at employers you never apply to")
        queue = offered

    theirs = [q for q in queue if by_hand(q.url)]
    queue = [q for q in queue if not by_hand(q.url)]

    tracker_path = Path(tracker) if tracker else out_dir / DEFAULT_TRACKER_NAME
    job_log_text = job_log.read_text(encoding="utf-8") if job_log and job_log.exists() else ""
    # An older version keyed names by their ASCII letters and digits alone; the
    # roles that shared one of its ledger's keys are named once (load_tracker,
    # _shared_before, _say_shared), and a pre-fill this ledger did not write is
    # not read as the agent's (load_writeback's ready_keys).
    before: dict[str, list[TrackedRole]] = {}
    existing = load_tracker(tracker_path, before=before)
    ready_keys = frozenset(t.key for t in existing if t.status == READY_STATUS)
    recorded = {t.key: t.status for t in existing}
    shared: dict[str, list[tuple[str, str]]] = {}
    if before:
        apps = co / "data" / "applications.md"
        rows = _data.parse_applications(apps) if apps.exists() else []
        shared = _shared_before([(q.company, q.role) for q in queue]
                                + [(r["company"], r["role"]) for r in rows], before)
    # Fold in any statuses the agent wrote into the previous work-order(s) — one
    # per site now, plus a legacy combined file if one predates the upgrade —
    # before we overwrite them.
    written_back: list[TrackedRole] = []
    writeback = load_all_writeback(out_dir, now=now, ready_keys=ready_keys, every=written_back)
    known = {norm_company(q.company) for q in [*queue, *theirs] if q.company}

    tracked = reconcile(job_log_text, existing, writeback=writeback, known_companies=known)
    if shared:
        # Said before the ledger is stamped (write_tracker below), since it is
        # said only on the run that stamps it.
        _say_shared(shared, tracked, co / "data" / "applications.md")
    # #178: expire stale claims before the write (_expire_stale_claims), and
    # name them, because a role silently missing from every work-order is how
    # this was found.
    ttl = claim_ttl_hours()
    tracked, stale = _expire_stale_claims(tracked, now=now, ttl_hours=ttl)
    write_tracker(tracker_path, tracked)

    applications = co / "data" / "applications.md"
    cards = state_sync.board_rows(applications) if applications.exists() else []
    acted_on = [*tracked, *_sent_on_the_board(co, cards)]
    # Only the session employers' own sites are in can gain a role from the lookup.
    looked = _is_combined(board) or board == OTHER_BOARD
    held: list[QueueRole] = []                   # the same job as another, so not offered
    forms = waiting_forms(tracked, written_back)
    if theirs and looked:
        # A claim made on the board itself may have been sent there, so it gets no link.
        links = _employer_links(co, theirs, [*acted_on, *(t for t in stale if not t.employer_url)], written_back,
                                forms=forms, others=queue, never=never, limit=limit)
        held = [q for q in theirs if links.get(_opening(q)) == ""]
        theirs = [replace(q, employer_url=links.get(_opening(q), "")) for q in theirs]
        if given := [q for q in theirs if q.employer_url]:
            print(f"[handoff] {len(given)} role(s) found on {BY_HAND_NAMES} are offered at the employer's own posting")
            queue, theirs = [*queue, *given], [q for q in theirs if not q.employer_url]
    left = _left_to_the_person(theirs, tracked, stale, [t for t in written_back if _opening(t) in forms], cards, queue,
                               looked=looked)
    # A claim among them stays in the ledger, which keeps the title from an agent, and
    # is said again until the person marks the card.
    if kept := [t for t in stale if any(t is x for x, _ in left)]:
        stale = [t for t in stale if not any(t is k for k in kept)]
        tracked, acted_on = [*tracked, *kept], [*acted_on, *kept]
        write_tracker(tracker_path, tracked)
    # Not one whose card has moved on, or whose twin was applied to: that won't come back.
    back = {_opening(q)[0] for q in queue} - {t.key for t in acted_on}
    if again := sorted((t for t in stale if t.key in back), key=lambda t: t.key):
        names = ", ".join(f"{t.company} - {t.role}" for t in again)
        print(f"[handoff] re-offered {len(again)} role(s) whose claim went stale "
              f"(>{ttl:g}h; each returns on its site's next build): {names}")
    for t, at in left:
        if t.status == READY_STATUS:
            print(f"[handoff]   already filled in, and yours to check and send: {t.company} - {t.role}: {at}")
        else:
            print("[handoff]   an agent had started this one and may have sent it, so look at the site's own list of "
                  f"your applications first: {t.company} - {t.role}: {at}")
    # The employer's posting an agent worked on, now a card of its own under another name.
    worked = {_data._posting(t.employer_url): t.key for t in acted_on if t.employer_url}
    twins = [q for q in queue if not q.employer_url
             and worked.get(_data._posting(q.url), _opening(q)[0]) != _opening(q)[0]]
    held += twins
    queue = [q for q in queue if q not in twins]

    # #180: a role whose recorded work location is outside every commutable
    # search-pass metro sorts below every reachable one and is labelled. The
    # verdict rides in on the queue rows (the tracker parser derives it), so
    # there is nothing to compute here — only to report, because a config the
    # parser could not read makes the whole gate a silent no-op.
    # `load_search_config` is deliberately total, so a missing file, a syntax
    # error or a PyYAML-less venv all end as "no commutable metros" and every
    # row comes back reachable — indistinguishable, in the output, from a
    # candidate who really can reach everything. This is a feature whose only
    # failure mode is invisibility, so the two cases say different things.
    commutable = commutable_area()
    # Excluded Skips are not "sorted last": they are not in any work-order.
    away = sum(1 for q in queue if q.area and not q.skip_decided)
    if not commutable:
        print("[handoff] out of area: gate OFF -- no commutable metros in the search "
              "config (no non-remote pass with a location, or the config is unreadable)")
    elif from_export and not away:
        # The tracker path derives the verdict from each row's Notes; the export
        # has no Notes cell, so a jsonl written without an `area` key demotes
        # nothing — which must not print as "nothing is out of area".
        print(f"[handoff] out of area: gate OFF -- the scored export at {queue_path} "
              "carries no `area` field (the tracker queue derives it from Notes)")
    else:
        print(f"[handoff] out of area: {away} of {len(queue)} queued roles need presence "
              f"outside {', '.join(commutable)} (sorted last)")

    # One session per site the scraper searches from (ranked + limited within
    # each site). A specific --board narrows the build to that one site.
    skipped: list[QueueRole] = []
    sessions = build_sessions(
        _without_sent_forms(queue, tracked, forms, applications, [*theirs, *(t for t, _ in left)]),
        acted_on, limit=limit, skipped=skipped, forms=forms)
    # #183: said, because a role that silently stops appearing is the failure
    # this build is careful to name. Counted by the build itself, so a Skip that
    # was tracked already or comes back as a filled form is not in it.
    if skipped:
        print(f"[handoff] evaluator Skip: {len(skipped)} of {len(queue)} queued roles not "
              "offered as fresh roles (tagged in the UI, where dropping the card on "
              "Evaluated overrules it, for the next build)")
    offered = [i for items in sessions.values() for i in items]
    if not _is_combined(board):
        sessions = {board: sessions.get(board, [])}

    if tailor:
        try:
            if tailor_min_score is not None:
                min_score = tailor_min_score
            else:
                # The line an apply kit tailors by too, from the one place it is
                # read. Inside the guard, as the tailor is: a machine without the
                # résumé stack still gets its work-order.
                from pipeline.apply_kit import tailor_line
                min_score = tailor_line()
            tailor_fn = _make_tailor_fn(co.resolve(), out_dir)
        except ImportError as e:
            print(f"[handoff] --tailor unavailable ({e}) — emitting the work-order without resume files")
        else:
            # Every session's rows in one pass, in the order the sessions rank
            # them (reachable first, then score), so the pool's first row warms
            # the tailor on the best one. Rows are mutated in place, so the
            # session lists see the attached resume.
            all_items = sorted((i for items in sessions.values() for i in items),
                               key=lambda i: (bool(i.area), -i.score))
            enrich_with_resumes(all_items, tailor_fn, min_score=min_score,
                                workers=max(1, workers or env_int("BATCH_CONCURRENCY", 3)))

    # A long tailor run leaves a window where a live agent session wrote new
    # statuses into an old work-order — drop those rows from each session and
    # fold the statuses into the tracker rather than clobbering (double-apply
    # risk). One read of every per-site file (+ the legacy one), shared across
    # sessions (load_all_writeback is directory-wide, not per-session).
    # A claim pruned above is still on disk until its file is rewritten; read
    # back here it would drop the row this run just re-offered and re-enter the
    # ledger with a new clock. Drop exactly what the first pass pruned, rather
    # than re-judging it: the first pass aged it by the ledger's first-seen
    # stamp, which this read cannot see.
    pruned = {t.key for t in stale}
    every: list[TrackedRole] = []
    late = [t for t in load_all_writeback(out_dir, now=now, ready_keys=ready_keys, every=every)
            if not (t.status == "claimed" and t.key in pruned)]
    for b in list(sessions):
        sessions[b], _ = drop_late_writeback(sessions[b], out_dir, late=late, every=every)
    if late:
        # Same newer-wins rule as reconcile: a ready pre-fill the agent moved on
        # during the window must not outrank the status it typed over it.
        tracked = merge_tracked(_supersede_ready(tracked, late), late)   # late already deduped
        write_tracker(tracker_path, tracked)

    # Reflect newly applied/skipped roles into career-ops' applications.md so they
    # surface in the UI Kanban and, via the queued override -> edit-tracker push,
    # the cloud. Gated on the row still being Evaluated on the board (never clobbers
    # a further-along status); role-status.jsonl stays the dedup ledger regardless.
    synced = sync_tracker_statuses(late, co / "data" / "applications.md", recorded=recorded,
                                   every=every)
    if synced:
        print(f"[handoff] applications.md: marked {synced} role(s) from agent writeback")
    # An outcome written just now for one of them is on the board already, and
    # any other status is said, since the ledger may hold only another's.
    settled = [t for t in every if t.status in _TRACKER_STATUS]
    held += [q for q in other_openings([*queue, *theirs], [*tracked, *acted_on, *settled], offered) if q not in held]
    said = {_opening(t) for t in [*held, *tracked, *settled]}
    if not looked:                               # another site's session may still have it
        said |= {(role_key(str(r.get("company") or ""), str(r.get("role") or "")),
                  _data._posting(_found_url(r.get("found_as")))) for f in _work_order_jsonls(out_dir) for r in _iter_jsonl(f)}
    if yours := [q for q in theirs if _opening(q) not in said and not q.skip_decided]:
        print(f"[handoff] left out {len(yours)} role(s) on {BY_HAND_NAMES}, or whose form checks for bots, "
              "where no agent applies: send those yourself, with Apply kit on each card")
    if held:
        status_of = {_opening(t): f", written back as {t.status}" for t in every}
        print(f"[handoff] not offered: {len(held)} role(s) with the same company and title, or the same "
              "posting, as one already offered or recorded, so that nobody applies to one job twice. If one is a "
              "separate opening, use Hand off or Apply kit on its card:")
        for q in held[:_LOG_LIMIT]:
            print(f"[handoff]   {q.company} - {q.role} (row {q.num}, {q.score:g}/5"
                  f"{status_of.get(_opening(q), '')}): {q.url}")
        if len(held) > _LOG_LIMIT:
            print(f"[handoff]   and {len(held) - _LOG_LIMIT} more")

    # Write one next-roles-<site>.{jsonl,md} per session. The md's "excluded"
    # counter is the tracked roles NOT in a session — every status but
    # ready-to-submit, which build_work_order re-emits rather than subtracts.
    excluded = sum(1 for t in tracked if t.status != READY_STATUS)
    written: set[Path] = set()
    for b, items in sessions.items():
        jsonl_path, md_path = work_order_paths(out_dir, b)
        atomic_write_text(jsonl_path, render_work_order_jsonl(items))
        atomic_write_text(md_path, render_work_order_md(
            items, board=b, total_queue=len(queue), touched=excluded,
            skipped=len(skipped)))
        written.update((jsonl_path, md_path))

    # Empty any leftover work-order file whose site produced nothing this run so
    # an agent never re-works a stale list. On a build-all run that's every
    # not-written file; a narrowed build must leave the OTHER sites' sessions
    # intact — but the legacy combined next-roles.jsonl is never a valid per-site
    # session, so it's always swept (else a pre-upgrade file lingers), and so is
    # one for a site no agent is given (BY_HAND_BOARDS).
    combined = _is_combined(board)
    for stale in _work_order_jsonls(out_dir):
        if stale in written:
            continue
        if (not combined and stale.name != WORK_ORDER_JSONL
                and _board_from_filename(stale.name) not in BY_HAND_BOARDS):
            if _written_before(stale):
                _take_out_by_hand(stale)
            continue
        atomic_write_text(stale, render_work_order_jsonl([]))
        atomic_write_text(stale.with_suffix(".md"), render_work_order_md(
            [], board=_board_from_filename(stale.name),
            total_queue=len(queue), touched=excluded, skipped=len(skipped)))

    # ASCII-only: Windows consoles often run cp1252, where fancy arrows crash print.
    all_items = [i for v in sessions.values() for i in v]
    total_ready = sum(1 for i in all_items if i.resume_from == READY_STATUS)
    total_fresh = len(all_items) - total_ready
    print(f"[handoff] {len(queue)} scored -> {len(tracked)} tracked -> "
          f"{total_fresh} fresh + {total_ready} to finish across {len(sessions)} session(s) "
          f"(submit policy: {submit_policy()})")
    print(f"[handoff] tracker:    {tracker_path}")
    for b in sorted(sessions):
        print(f"[handoff] session {b}: {work_order_paths(out_dir, b)[0]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Argparse wrapper over run() for `python -m pipeline.handoff`."""
    ap = argparse.ArgumentParser(
        prog="handoff",
        description="Build the browser-agent work-order from the scored queue.",
    )
    ap.add_argument("--queue", type=Path, default=None,
                    help="Scored queue jsonl (default: output/evaluated-roles-by-score.jsonl)")
    ap.add_argument("--job-log", type=Path, default=None,
                    help="JOB_LOG.md to reconcile historical statuses from "
                         "(default: the HANDOFF_JOB_LOG env var, if set)")
    ap.add_argument("--tracker", type=Path, default=None,
                    help=f"Status tracker path (default: <out-dir>/{DEFAULT_TRACKER_NAME})")
    ap.add_argument("--out-dir", type=Path, default=None,
                    help="Directory for the work-order files (default: output/handoff)")
    ap.add_argument("--bootstrap-dir", action="store_true",
                    help="Just create + seed the handoff directory (README) and exit — "
                         "no queue/build. Used by setup to prepare the folder up front.")
    ap.add_argument("--board", choices=["both", *sorted(KNOWN_BOARDS)], default="both",
                    help="Restrict the build to one site's session (default: both = "
                         "a session per site the scraper searches from)")
    ap.add_argument("--limit", type=int, default=None,
                    help="Cap EACH site's session to the top N roles (per-site, not a global total)")
    ap.add_argument("--tailor", action="store_true",
                    help="Pre-tailor a candidate-named resume per row — built from "
                         "the handoff PROFILE.md and your tailoring preferences "
                         "(needs an LLM key, python-docx and LibreOffice) — so the "
                         "work-order ships ready-to-upload files")
    ap.add_argument("--tailor-min-score", type=float, default=None,
                    help="Only pre-tailor rows scoring >= this "
                         f"(default: APPLY_TAILOR_MIN_SCORE env, else {APPLY_MIN_SCORE})")
    ap.add_argument("--career-ops", type=Path, default=None,
                    help="career-ops install for --tailor caching "
                         "(default: CAREER_OPS_PATH env, else ./career-ops)")
    args = ap.parse_args(argv)
    if args.bootstrap_dir:
        readme = bootstrap_handoff_dir(args.out_dir or default_out_dir(),
                                       career_ops=args.career_ops)
        print(f"[handoff] seeded {readme}")
        return 0
    return run(
        queue_path=args.queue, job_log=args.job_log, tracker=args.tracker,
        out_dir=args.out_dir, board=args.board, limit=args.limit,
        tailor=args.tailor, tailor_min_score=args.tailor_min_score,
        career_ops=args.career_ops,
    )


if __name__ == "__main__":
    line_buffer_stdout()

    import sys
    sys.exit(main())
