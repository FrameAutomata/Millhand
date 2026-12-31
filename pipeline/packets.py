"""Once a day: get the best few roles ready to apply to, and say so.

    python -m pipeline.packets [--limit 5] [--no-send]

Takes the roles worth applying to (role_select: still Evaluated, above the
tailoring line, in reach, not an employer the person never applies to), best
first. Each becomes one of two things:

- **A packet**, its apply kit, to apply with by hand, until `--limit` of them are
  ready. A kit that is still current costs nothing, so a day on which nobody
  applied builds nothing new.
- **An application**, its employer's form filled in and waiting for the person's
  yes (pipeline/apply_form.py), where the search config says `applications:
  prepare: true` and the form filler knows the form. As many wait at once as may
  be sent in a day (`per_day`). **Nothing is ever sent from here.** Those already
  waiting come first: one that was cut short, or that an answer given since or a
  new résumé has moved on, is filled in again. A form that can't be filled in
  leaves its role a packet, and one that failed sits out a few runs (`_sit_out`).

Left out: a posting that has closed, a recruiter's posting that names no employer
(counted as waiting for the person's decision), a third role at one employer, and
a job already applied to, whichever board it was found on.

With no AI to be had, what is ready stays, and nothing that needs it is built. With a
search config that can't be read nothing is prepared at all: it says who is on the
never-apply list.

The list is `packets.json` under career-ops' output; the board marks those roles
(`flag`) and shows them on their own. One Discord message a day says how many are
ready, and one more goes out for each application (pipeline/notices.py). **None
names a company, a role or a score**, and neither does anything printed here: what
the work prints, which does, goes to `packets.log` beside the list, on this machine
only.

Runs where the board does, from a timer, or by hand. It spends the AI key the
board's own Build button does."""
from __future__ import annotations

import argparse
import contextlib
import html
import json
import time
import traceback
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from pipeline import (application_card, applications, apply_form, apply_kit, employer_posting, form_runner, hosted,
                      kit_files, never_apply, notices, role_select, screen, search_config, state_sync)
from pipeline._batch_common import atomic_write_text, env_int, identity_key
from pipeline.applications import APPLIED, APPROVED, BY_HAND, CODE, OPEN, READY as FILLED_IN, SENDING, UNCONFIRMED, Refused
from pipeline.stdio import line_buffer_stdout

ROOT = Path(__file__).resolve().parent.parent
PACKETS_JSON = Path("output") / "packets.json"
PACKETS_LOG = Path("output") / "packets.log"

LIMIT_ENV = "PACKETS_LIMIT"
DEFAULT_LIMIT = 5
PER_EMPLOYER = 2             # ready, waiting or already applied to
MAX_FAILURES = 3             # in a row: the AI, or the browser, is down, and the next would fail too
LOOKUPS = 20                 # roles whose employer is looked up in a day, before its applications are picked
# Seconds to wait while the board is filling in or sending: as long as a send there does,
# since the ones queued there may go first each time.
TURN = applications.LONGEST_WAIT
CUT_SHORT = 3600             # seconds after which nobody can still be getting one ready
LONGEST_REST = 3             # runs a form that keeps failing sits out

READY, ASK = "ready", "ask"
FAILED, ASKED, UNBUILT = "failed", "asked", "unbuilt"        # what the next run is to know: `_sit_out`, `_whom_to_ask`, `_stuck`
# A role in one of these is not one the person has applied to.
_NOT_APPLIED = {"Evaluated", "Discarded", "SKIP"}

BLOCKED, STOPPED, UNREADABLE, BUSY = "blocked", "stopped", "unreadable", "busy"


def _log(text: str) -> None:
    print(f"[packets] {text}")


@dataclass
class Day:
    """What one run found and made. Counts and keys, no names."""
    ready: list[str] = field(default_factory=list)       # kit keys
    ask: list[str] = field(default_factory=list)
    new: int = 0             # of `ready`, how many were not ready last time
    closed: int = 0
    failed: int = 0          # kits that couldn't be built
    in_a_row: int = 0
    forms: int = 0           # how many applications may be waiting or on their way at once
    trouble: str = ""        # why no form is filled in though the person asked for it
    waiting: list[str] = field(default_factory=list)     # applications it is the person's turn for
    others: int = 0          # under way, and not their turn: approved, or being got ready now
    made: int = 0            # of `waiting`, how many are today's
    filled: int = 0          # forms filled in today, one they had to answer something for first included
    read: int = 0            # forms opened today
    barred: int = 0          # of those, how many the person's hidden_check setting leaves to them
    missed: int = 0          # in a row: the form filler itself failed
    bad: set[str] = field(default_factory=set)           # the forms it failed on
    resting: set[str] = field(default_factory=set)       # the forms that sit this run out
    unbuilt: set[str] = field(default_factory=set)       # the roles, by kit key, whose kit couldn't be built today
    last: set[str] = field(default_factory=set)          # and in the last run, if they were enough to stop it
    rested: bool = False     # did a form that would have been opened sit this run out?

    @property
    def broke(self) -> bool:
        return self.in_a_row >= MAX_FAILURES

    @property
    def room(self) -> bool:
        """May one more form be opened?"""
        return len(self.waiting) + self.others < self.forms and self.read < 2 * self.forms

    def fills(self, form: str) -> bool:
        """Is this form to be tried today?"""
        return bool(form and self.forms) and not self.trouble and self.missed < MAX_FAILURES and form not in self.resting

    def miss(self, form: str, why: str) -> None:
        """The form filler failed on this form. A fault that isn't the form's own ends the
        forms for today, and is nothing for it to sit out."""
        if applications.stopped():               # by the person, while this ran
            self.forms, self.trouble = 0, STOPPED
        elif why == applications.BUSY:           # the person is sending some, which is no fault at all
            self.trouble = BUSY
        elif why.startswith((form_runner.WHY["browser"], apply_form.NO_ANSWER)):
            self.missed = MAX_FAILURES
        else:
            self.missed += 1
            self.bad.add(form)

    @property
    def nothing_new(self) -> bool:
        """Were roles there to prepare that couldn't be?"""
        return self.broke or self.trouble == UNREADABLE or bool(self.failed) and not (self.ready or self.waiting)


# ── which roles ──────────────────────────────────────────────────────────────

def candidates(rows: list[dict], jobs: list) -> list[tuple[dict, object]]:
    """(row, job) for each of `jobs` in reach, best score first and the newest
    evaluation first among equals; one per kit."""
    by_num = {str(r.get("num", "")): r for r in rows}
    out, seen = [], set()
    for job in jobs:
        row, key = by_num.get(job.num), kit_files.kit_key(job.url, job.role)
        if row is not None and not job.area and key not in seen:
            seen.add(key)
            out.append((row, job))
    out.sort(key=lambda pair: str(pair[0].get("date") or ""), reverse=True)
    out.sort(key=lambda pair: -pair[1].score)
    return out


def _names(company: str, role: str) -> tuple[str, str]:
    """An employer and a title as compared here. Some boards hand a name over
    still written as HTML ("Smith &amp; Co"), which is the same employer."""
    return identity_key(html.unescape(company or "")), identity_key(html.unescape(role or ""))


def _closed(co: Path, job) -> bool:
    """Whether the posting is certainly gone: the employer's own site said so, or the
    job board does now. Anything unsure is open."""
    if apply_kit._employer(co, job).get("closed"):
        return True
    if screen.indeed_job_key(job.url):
        if not screen.indeed_liveness_available():
            return False                     # a hosted board leaves these to the daily's re-check
    elif not screen.linkedin_guest_jd_url(job.url):
        return False
    return any(result == "expired" for _job, result, *_ in
               screen.classify_liveness_each([job], lambda j: j.url, max_workers=1))


class _Taken:
    """The jobs that need no preparing: applied to, or got ready already."""

    def __init__(self) -> None:
        self.openings: set = set()           # (employer, title), and the names of applications
        self.employers: Counter = Counter()
        self.done: set[str] = set()          # kit keys there is nothing more to do for today

    def add(self, company: str, role: str, form: str = "") -> None:
        names = _names(company, role)
        self.employers[names[0]] += names not in self.openings
        self.openings |= {names, form} - {""}

    def has(self, company: str, role: str, form: str = "") -> bool:
        names = _names(company, role)
        return names in self.openings or bool(form) and form in self.openings

    def full(self, company: str) -> bool:
        return self.employers[_names(company, "")[0]] >= PER_EMPLOYER


# ── applications ─────────────────────────────────────────────────────────────

def _forms(co: Path, root: Path, *, owner: bool) -> tuple[int, str]:
    """(how many applications may wait at once, why none is filled in though the person
    asked for it). What an earlier run or the board left half done is put right first,
    whether or not they did."""
    from pipeline.app import features
    trouble, turn = "", 0                        # with none to fill in, whoever is at one now puts it right too
    with contextlib.suppress(Refused):
        turn = TURN if apply_form.prepares() else 0
    try:
        applications.settle(wait=turn)
    except (Refused, OSError) as exc:            # it is still busy, or a record can't be read
        print(f"[form] {exc}")
        trouble = BUSY if str(exc) == applications.BUSY else BLOCKED
    try:
        if not apply_form.prepares():            # as it says now: that may have taken an hour
            return 0, ""
    except Refused as exc:
        print(f"[form] {exc}")
        return 0, UNREADABLE
    if applications.stopped():
        return 0, STOPPED
    gap = features.first_blocker(features.application_gaps(co, hosted=owner, root=root))
    if gap:
        print(f"[form] {gap.message}")
        return 0, "" if gap.limit else BLOCKED   # a hosted board has nowhere to do it, and nobody there can help that
    return (0 if trouble == BLOCKED else apply_form.read_rules().per_day), trouble


def _in_hand(rows: list[dict], never) -> list[tuple[dict, dict]]:
    """(row, application) for each one under way whose role is still open, best first."""
    out = {}
    for app in application_card.records():       # of two for one row, the one that counts comes last
        if app["state"] in (OPEN, FILLED_IN, APPROVED, SENDING, CODE) and not apply_form.on_never_list(app, never):
            with contextlib.suppress(Refused):
                row = apply_form._on_board(rows, app)
                if row.get("status_canonical") == "Evaluated" and not row.get("never_apply"):
                    out[row["num"]] = row, app
    return sorted(out.values(), key=lambda pair: -(pair[0].get("score_value") or 0))


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _whom_to_ask(co: Path, jobs: list, asked: dict) -> list:
    """The roles whose employer is looked up today: those whose own link is no form that
    is known and that have no recent answer, best first among the ones never asked about
    and then the ones asked longest ago, so that each has its turn."""
    waiting = [job for job in jobs if not apply_form.id_in(job.url, job.company)
               and not employer_posting.saved(co, job, days=employer_posting.FRESH_DAYS)]
    return sorted(waiting, key=lambda job: asked.get(kit_files.kit_key(job.url, job.role), ""))[:LOOKUPS]


def _sit_out(last: dict, day: Day) -> dict:
    """{a form: [how many times in a row the form filler has failed on it, how many runs it
    now sits out]}. As many as it has failed, up to a point: a passing fault is soon over,
    and a form that never works must not use up the day's tries for the others."""
    out = {form: [times, left - 1] for form, (times, left) in last.items() if left > 0}
    for form in day.bad:
        times = last.get(form, [0])[0] + 1
        out[form] = [times, min(times, LONGEST_REST)]
    return out


def _look_up(co: Path, jobs: list, *, owner: bool) -> None:
    """Find the employers' own postings, where the forms are, in one go and with no AI.
    An answer a few days old is asked again, which is how a closed one is noticed."""
    from pipeline.career_ops_map import areas
    try:
        passes = [p for p in search_config.load_search_config().get("searches") or [] if isinstance(p, dict)]
        employer_posting.find(co, jobs, areas(passes), public_only=owner)
    except Exception as exc:                     # noqa: BLE001 - what is known already will do
        print(f"[form] the employers could not be asked ({type(exc).__name__}: {exc})")


def _left(co: Path, row: dict, app: dict) -> int:
    """How many things in it only the person can answer."""
    if not app.get("form"):
        return 0
    apply_form.accept_notices(co, app)
    return apply_form.unanswered(app, apply_form.sort_out(co, apply_form.job_for_row(row), app))


def _waits(co: Path, row: dict, app: dict) -> bool:
    return notices.waits(app, _left(co, row, app))


def _read(co: Path, row: dict, form: str, never, day: Day, *, owner: bool) -> dict | None:
    """Open this role's form, with no AI and nothing filled in. The application, or None
    when that failed, which says nothing about the role: it stays a packet."""
    day.read += 1
    try:
        app = apply_form.read_form(co, row, owner=owner, wait=TURN)
    except Refused as exc:
        print(f"[form] {exc}")
        app = application_card.of_row(co, row)
        if app and apply_form.on_never_list(app, never):
            return app
        day.miss(form, str(exc))
        return None
    if app["state"] == BY_HAND:                  # else filling it in says whether the form filler works
        day.missed = 0
        day.barred += app["why"] == form_runner.WHY["hidden_check"]
    return app


def _fill(co: Path, row: dict, app: dict, day: Day, *, owner: bool, opened: bool = False) -> dict:
    """Put the kit in and fill the form in, as far as that goes without the person. The
    kit is current. One somebody else has just changed is left as they have it. `opened`
    is whether its form was read just now, which shows that the form filler works."""
    try:
        if not app["kit"] or apply_form.outdated(co, row, apply_form.job_for_row(row), app, only_files=True):
            app = apply_form.with_kit(co, row, app, owner=owner, wait=TURN)
        if app["state"] == OPEN and not _left(co, row, app):
            app, opened = apply_form.fill_in(co, app, wait=TURN), True
            day.filled += app["state"] == FILLED_IN
        day.missed = 0 if opened else day.missed
    except Refused as exc:
        print(f"[form] {exc}")
        now = applications.load(app["id"])       # as it is on record, not as this left it
        if now.get("rev") == app.get("rev") or applications.stopped() or str(exc) == applications.BUSY:
            day.miss(app["id"], str(exc))        # else the person has just approved it, say
        app = now
    return app


def _finish(co: Path, root: Path, hand: list[tuple[dict, dict]], taken: _Taken, day: Day, *, owner: bool) -> None:
    """Take the applications already under way as far as they go without the person, and
    count those that wait for them. One the board or a terminal is at is left alone, and
    one whose form can't be filled in today is a packet, and takes no other's place."""
    applied = set(taken.openings)
    for row, app in hand:
        job = apply_form.job_for_row(row)
        key, new = kit_files.kit_key(job.url, job.role), not app["kit"]
        if applied & {_names(app["company"], app["role"]), app["id"]}:
            continue                             # on another board meanwhile
        try:
            print(f"── {app['company']} — {app['role']} ({app['id']}, {app['state']})")
            ours = app["state"] in (OPEN, FILLED_IN) and (app["kit"] or applications.age(app) > CUT_SHORT)
            if day.forms and app["state"] in (OPEN, FILLED_IN) and _closed(co, job):
                day.closed += 1
                taken.done.add(key)
                continue
            if ours and day.fills(app["id"]) and not _stuck(co, row, key, day) and _kit(co, root, row, key, day, owner=owner):
                app = _fill(co, row, app, day, owner=owner)
            if app["state"] == BY_HAND:
                continue
            if _waits(co, row, app):
                day.waiting.append(app["id"])
                day.made += new
            elif app["state"] == OPEN and ours:
                continue
            else:
                day.others += 1
        except Exception:                        # noqa: BLE001 - one bad one must not cost the day
            traceback.print_exc()
            day.failed += 1
        taken.add(app["company"], app["role"], app["id"])


def _on_record(co: Path, row: dict, rows: list[dict], never) -> tuple[bool, dict | None]:
    """(is this role to be left out today?, its application when that leaves the form to
    the person, today at least). One that was sent, or is under way on another row of the
    same job, needs no second. The board may have done either since this run began."""
    if not applications.names():
        return False, None
    try:
        app = application_card.of_row(co, row)
    except Refused as exc:                       # it may be the record of one that was sent
        print(f"[form] {exc}")
        return True, None
    if app is None:
        return False, None
    if apply_form.on_never_list(app, never):
        return True, None
    form = apply_form.form_of(co, apply_form.job_for_row(row))
    if form and form != app["id"] and not applications.sent_at(app["id"]):
        return False, None                       # posted again since, and read there
    if app["state"] == BY_HAND:
        return False, app if apply_form.still_by_hand(co, row, app) else None
    if apply_form.is_for(app, row):              # `open` is one that wouldn't fill in (_finish)
        return app["state"] != OPEN, app
    own = [r.get("status_canonical") for r in rows if apply_form.is_for(app, r)]
    return "Evaluated" in own or "SKIP" in own, None


# ── the day's run ────────────────────────────────────────────────────────────

def _load(co: Path) -> dict:
    try:
        saved = json.loads((co / PACKETS_JSON).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def _stuck(co: Path, row: dict, key: str, day: Day, *, first: bool = False) -> bool:
    """Does this role need a kit that isn't to be tried now? The AI is down, or it was
    paid for today already. Or it was one of those that stopped the last run, which is no
    reason once the others have had their turn, or for one that goes `first` all the same."""
    return ((day.broke or key in day.unbuilt or key in day.last and not first)
            and apply_kit.would_spend(co, row))


def _kit(co: Path, root: Path, row: dict, key: str, day: Day, *, owner: bool) -> bool:
    """Build this role's kit unless it is current. Whether it is complete now."""
    try:
        if not apply_kit.would_spend(co, row):
            return True
        apply_kit.build(co, root, row, hosted=owner, public_only=owner,
                        spend=lambda *paid: print("[spend] feature=packets", *paid))
        done = not apply_kit.would_spend(co, row)
    except Exception:                            # noqa: BLE001 - counted, and the next role goes on
        traceback.print_exc()
        done = False
    if done:
        day.in_a_row = 0
    else:
        day.failed += 1
        day.in_a_row += 1
        day.unbuilt.add(key)
    return done


def gather(co: Path, root: Path, day: Day, *, limit: int, owner: bool) -> Day:
    """Get up to `limit` kits and `day.forms` applications ready, and record the kits."""
    last = _load(co)
    was_ready, failed, asked = last.get(READY) or [], last.get(FAILED) or {}, last.get(ASKED) or {}
    unbuilt = last.get(UNBUILT) or []
    day.last = set(unbuilt if len(unbuilt) >= MAX_FAILURES else [])
    day.resting = {form for form, (_, left) in failed.items() if left > 0}
    rows = state_sync.board_rows(co / "data" / "applications.md")
    pairs = candidates(rows, role_select.select(co, min_score=apply_kit.tailor_line()))
    never, taken = never_apply.listed(root=search_config.ROOT), _Taken()
    for r in rows:
        if r.get("status_canonical") not in _NOT_APPLIED:
            job = role_select.job_for_row(r)
            taken.add(r.get("company", ""), r.get("role", ""), apply_form.form_of(co, job) if job else "")
    for app in application_card.records():
        if app["state"] in (APPLIED, UNCONFIRMED):
            taken.add(app["company"], app["role"], app["id"])
    hand = _in_hand(rows, never)
    if day.forms:
        keys = {kit_files.kit_key(job.url, job.role): job for _, job in pairs}
        ask = _whom_to_ask(co, [job for _, job in pairs], asked)
        # What is on the list at a known form is asked about too: nothing else says that it has closed.
        theirs = {app["id"] for app in application_card.records() if application_card._tag(app) == BY_HAND}
        listed = [job for key, job in keys.items() if (form := apply_form.id_in(job.url, job.company))
                  and (key in was_ready or form in theirs)]
        _look_up(co, [*(apply_form.job_for_row(r) for r, _ in hand), *listed, *ask], owner=owner)
        # An answer that couldn't be kept is remembered here, or it would be asked for every day.
        now = _utc()
        asked = {key: now if job in ask else asked[key] for key, job in keys.items() if job in ask or key in asked}
    _finish(co, root, hand, taken, day, owner=owner)
    # The kits that stopped the last run wait for the others, or they would stop every run.
    # One on the list keeps its place there, and is tried every other run.
    pairs.sort(key=lambda pair: kit_files.kit_key(pair[1].url, pair[1].role) in day.last - set(was_ready))
    for row, job in pairs:
        full = len(day.ready) >= limit
        if full and not day.room:
            break
        key = kit_files.kit_key(job.url, job.role)
        if key in taken.done or taken.full(job.company) or taken.has(job.company, job.role):     # one posted twice is one job
            continue
        try:
            _one(co, root, row, job, key, rows, never, taken, day, full=full, keep=key in was_ready, owner=owner)
        except Exception:                        # noqa: BLE001 - one bad role must not cost the day
            traceback.print_exc()
            day.failed += 1
            day.in_a_row += 1
    day.new = len(set(day.ready) - set(was_ready))
    atomic_write_text(co / PACKETS_JSON, json.dumps(
        {"made_at": datetime.now().isoformat(timespec="seconds"), READY: day.ready, ASK: day.ask,
         FAILED: _sit_out(failed, day), ASKED: asked, UNBUILT: sorted(day.unbuilt)}, indent=1) + "\n")
    return day


def _one(co: Path, root: Path, row: dict, job, key: str, rows, never, taken: _Taken, day: Day, *, full: bool, keep: bool,
         owner: bool) -> None:
    """One role: an application if its form can be filled in, else a packet. With the
    packets `full` it is only looked at for its form. One to `keep` was ready last time,
    and stays so if its kit is out of date and can't be built again."""
    form = apply_form.form_of(co, job)
    stuck = _stuck(co, row, key, day, first=not keep)
    if taken.has(job.company, job.role, form):
        return
    leave, app = _on_record(co, row, rows, never)
    day.rested |= form in day.resting
    try_form = (not stuck and app is None and day.room and day.fills(form)
                and bool(row.get("report_num")) and bool(apply_form.address(co, job)))       # the board opens it by its report
    if leave or full and not try_form:
        return
    print(f"── {job.company} — {job.role} ({key})")
    if apply_kit._ask_first(co, job):
        if not full:
            day.ask.append(key)
        return
    if stuck and not keep:
        return
    if _closed(co, job):
        day.closed += 1
        return
    if try_form:
        app = _read(co, row, form, never, day, owner=owner)
        if app and apply_form.on_never_list(app, never):
            return
    if app and app["state"] == BY_HAND and app["why"] == form_runner.WHY["closed"]:
        day.closed += 1
        return
    by_hand = not try_form or app is None or app["state"] == BY_HAND
    if full and by_hand:
        return
    built = not stuck and _kit(co, root, row, key, day, owner=owner)
    if not built and not keep:
        return
    if by_hand and apply_kit._ask_first(co, job):            # its description is known only now
        day.ask.append(key)
        return
    if apply_kit._employer(co, job).get("closed"):
        day.closed += 1
        return
    if built and not by_hand:
        app = _fill(co, row, app, day, owner=owner, opened=True)
        if _waits(co, row, app):
            day.waiting.append(app["id"])
            day.made += 1
            taken.add(job.company, job.role, app["id"])
            return
        if app["state"] not in (OPEN, BY_HAND):              # they have approved it meanwhile, say
            day.others += 1
            taken.add(job.company, job.role, app["id"])
            return
    if by_hand and _on_record(co, row, rows, never)[0]:      # filled in on the board while its kit was built
        taken.add(job.company, job.role, form)
    elif not full:
        day.ready.append(key)
        taken.add(job.company, job.role, form)


def flag(career_ops, rows: list[dict]) -> None:
    """Set `packet` on each row: "ready", "ask" (find out who the employer is first)
    or "". Only a role still Evaluated has one, so one marked Applied or
    skipped leaves the list at once."""
    saved = _load(Path(career_ops))
    kinds = {key: kind for kind in (ASK, READY) for key in saved.get(kind) or [] if isinstance(key, str)}
    for row in rows:
        row["packet"] = ""
        if not kinds or row.get("status_canonical") != "Evaluated":
            continue
        job = role_select.job_for_row(row)
        if job is not None:
            row["packet"] = kinds.get(kit_files.kit_key(job.url, job.role), "")


# ── the messages ─────────────────────────────────────────────────────────────

def _are(n: int, what: str, many: str) -> str:
    return f"{n} {what} is" if n == 1 else f"{n} {many} are"


def _why() -> str:
    return apply_form.or_ask(" The log says why.")


def message(day: Day) -> str:
    """The day's one message, or "" when there is nothing to say. Counts and a link, no names."""
    lines, waiting = [], len(day.waiting)
    if day.trouble == UNREADABLE:
        return "\n".join(filter(None, ("Your search settings can't be read, so nothing was got ready today." + _why(),
                                       notices.link("#ready"))))
    if day.trouble == STOPPED:
        lines.append(f"Applications are stopped, so no {'more ' if day.filled else ''}forms were filled in.")
    elif day.forms and waiting:
        full = not day.made and waiting + day.others >= day.forms
        lines.append(_are(waiting, "application", "applications") + " waiting for you"
                     + (", so no new ones were filled in." if full else "."))
    if day.trouble == BUSY:
        lines.append(f"The board was busy with other applications, so no {'more ' if day.filled else ''}forms were filled in today.")
    elif day.trouble == BLOCKED or day.missed >= MAX_FAILURES or day.missed and not waiting:
        lines.append(f"{'Some forms' if day.filled else 'Forms'} couldn't be filled in today." + _why())
    elif day.barred and day.barred == day.read:
        lines.append("The forms opened today check for bots out of sight, and your settings leave those to you."
                     + (" To have them sent from the board, ask whoever runs this server." if hosted.owner_mode()
                        else " The setting is hidden_check, under applications."))
    elif day.forms and day.rested and not (day.read or waiting or day.others):
        lines.append("Forms couldn't be filled in lately, so none was tried today. They are tried again within a few days.")
    if ready := len(day.ready):
        fresh = "" if day.new == ready else f", {day.new} of them new" if day.new else ", none of them new"
        lines.append(_are(ready, "role", "roles") + f" ready to apply to by hand{fresh}.")
    if day.nothing_new:
        lines.append("New ones couldn't be prepared today." + _why())
    if ask := len(day.ask):
        lines.append(f"{ask} role{'s need' if ask != 1 else ' needs'} a decision from you first.")
    return "\n".join(filter(None, (*lines, notices.link("#ready")))) if lines else ""


def news(co: Path, waiting: list[str]) -> list[tuple[str, str, str, str]]:
    """What there is to say of each application, for notices.tell: how one ended, unless
    they have moved its role on, and that one of `waiting` waits for them."""
    out = []
    rows = state_sync.board_rows(co / "data" / "applications.md") if applications.names() else []
    for app in application_card.records():
        if notices.moved_on(rows, app):
            continue
        left = None
        if app["id"] in waiting:
            with contextlib.suppress(Refused):   # its row has changed while this ran
                left = _left(co, apply_form._on_board(rows, app), app)
        what, text = notices.about(app, left)
        if text:
            out.append((app["id"], what, text, app["ref"]))
    return out


def run(co: Path, root: Path, *, limit: int, owner: bool, notify: bool = True, urlopen=None) -> int:
    from pipeline.app import features
    path = co / PACKETS_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    day, gap, say = Day(), None, []
    with open(path, "w", encoding="utf-8", buffering=1) as log, \
            contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
        try:
            day.forms, day.trouble = _forms(co, root, owner=owner)
            gap = features.first_blocker(features.kit_gaps(co, hosted=owner))
            if gap:
                print(gap.message)
                day.in_a_row = MAX_FAILURES      # as if the AI were down
            if day.trouble != UNREADABLE:
                gather(co, root, day, limit=limit, owner=owner)
            say = news(co, day.waiting if day.forms else []) if notify else []
        except Exception:                        # noqa: BLE001 - into the log, since it can name things
            traceback.print_exc()
            day.in_a_row = MAX_FAILURES
    if gap:
        _log(gap.message)
    _log(f"{len(day.ready)} ready ({day.new} new), {len(day.waiting)} applications waiting ({day.made} new), "
         f"{len(day.ask)} to decide on, {day.closed} closed, {day.failed} failed; details in {path}")
    if notify:
        if text := message(day):
            notices.send(text, urlopen=urlopen)
        for each in say:
            time.sleep(1)                        # Discord takes a few at a time
            notices.tell(*each, urlopen=urlopen)
    # A form filler that is down is for whoever runs the timer to hear of too.
    return 1 if day.nothing_new or day.trouble == BLOCKED or day.missed >= MAX_FAILURES else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pipeline.packets", description=__doc__.splitlines()[0])
    ap.add_argument("--limit", type=int, default=None,
                    help=f"how many to have ready (env {LIMIT_ENV}, default {DEFAULT_LIMIT})")
    ap.add_argument("--no-send", action="store_true", help="get them ready and send no message")
    args = ap.parse_args(argv)
    hosted.load_board_dotenv(ROOT)
    limit = env_int(LIMIT_ENV, DEFAULT_LIMIT) if args.limit is None else args.limit
    return run(hosted.career_ops_dir(ROOT), ROOT, limit=max(1, limit), owner=hosted.owner_mode(),
               notify=not args.no_send)


if __name__ == "__main__":
    line_buffer_stdout()
    raise SystemExit(main())
