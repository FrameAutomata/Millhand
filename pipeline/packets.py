"""Once a day: get the best few roles ready to apply to, and say so.

    python -m pipeline.packets [--limit 5] [--min-score 4.2] [--per-employer 2] [--no-send]

Takes the roles worth applying to (role_select: still Evaluated, above the
tailoring line, in reach, not an employer the person never applies to), best
first. Each becomes one of two things:

- **A packet**, its apply kit, to apply with by hand, until as many are ready as the
  person wants (`settings`, set on the board: 5 unless they say so, or no limit). A
  kit that is still current costs nothing, so a day on which nobody applied builds
  nothing new.
- **An application**, its employer's form filled in and waiting for the person's
  yes (pipeline/apply_form.py), where the search config says `applications:
  prepare: true`, or Auto is on, and the form filler knows the form. As many of
  them wait at once as the person set on the board for packets, 5 unless they did, or the
  `per_day` of the search config where it has one. **Nothing is ever sent from here**:
  what Auto sends goes from the board's server (pipeline/auto_apply.py). Those
  already waiting come first: one that was cut short, or that an answer given
  since or a new résumé has moved on, is filled in again. A form that can't be
  filled in leaves its role a packet, and one that failed sits out a few runs
  (`_sit_out`).

**With Auto on**, a form is read before any kit is built (`_by_itself`). One that
leaves nothing to the person goes by itself: it is filled in with their own résumé,
needs no AI, and takes no place of those that wait for them (`going`). One that needs
them while as many as may wait already do is `parked`: a packet until there is room, if
its score and its employer still let it in then. Where the person lets what an AI
wrote go unread (`ai_writing`), one that only needs something written gets its kit,
checked (pipeline/ai_check.py), and goes with that.

Left out: a posting that has closed, a recruiter's posting that names no employer
(counted as waiting for the person's decision), a third role at one employer (or as
they set it), and a job already applied to, whichever board it was found on.

A run takes on nothing new after `RUN_FOR`, and keeps the list as it goes: the next one
carries on where it stopped.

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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pipeline import (application_card, applications, apply_form, apply_kit, auto_apply, countries, employer_posting, form_runner, hosted,
                      kit_files, never_apply, notices, role_select, screen, search_config, state_sync)
from pipeline._batch_common import atomic_write_text, env_int, identity_key
from pipeline.applications import APPLIED, APPROVED, BY_HAND, CODE, OPEN, READY as FILLED_IN, SENDING, UNCONFIRMED, Refused
from pipeline.stdio import line_buffer_stdout

ROOT = Path(__file__).resolve().parent.parent
PACKETS_JSON = Path("output") / "packets.json"
PACKETS_LOG = Path("output") / "packets.log"

LIMIT_ENV = "PACKETS_LIMIT"
DEFAULT_LIMIT = 5
NO_LIMIT = 10 ** 6
PER_EMPLOYER = 2             # ready, waiting or already applied to
SETTINGS = "ready.json"      # what the person set on the board, beside Auto's settings
RUN_FOR = 2 * 3600           # seconds after which a run takes on nothing new: a timer may stop one that is still at it
OWN_MESSAGES = 5             # applications that wait which get a message of their own in a run; the day's counts them all
MAX_FAILURES = 3             # in a row: the AI, or the browser, is down, and the next would fail too
MOST_WASTED = 6              # in a row: whatever the AI writes can't be used, and it costs all the same
SPARE = 3                    # kits in a run for applications that were to go by themselves and then can't
LOOKUPS = 20                 # roles whose employer is looked up in a day, before its applications are picked
MOST_LOOKUPS = 60            # and with a higher limit, at most: they are all asked in one go, which has a time limit
# Seconds to wait while the board is filling in or sending: as long as a send there does,
# since the ones queued there may go first each time.
TURN = applications.LONGEST_WAIT
CUT_SHORT = 3600             # seconds after which nobody can still be getting one ready
LONGEST_REST = 3             # runs a form that keeps failing sits out

READY, ASK = "ready", "ask"
FAILED, ASKED, UNBUILT = "failed", "asked", "unbuilt"        # what the next run is to know: `_sit_out`, `_whom_to_ask`, `_stuck`
SAID = "said"                                                # while a run is on: the roles the last message told of
# A role in one of these is not one the person has applied to.
_NOT_APPLIED = {"Evaluated", "Discarded", "SKIP"}

BLOCKED, STOPPED, UNREADABLE, BUSY = "blocked", "stopped", "unreadable", "busy"


def _log(text: str) -> None:
    print(f"[packets] {text}")


# ── how much is kept ready ───────────────────────────────────────────────────

def _some(value, most: int) -> bool:
    """Is it a whole number of roles, or None for no limit?"""
    return value is None or type(value) is int and 1 <= value <= most


def _checked(values: dict) -> dict:
    """What the person set, or Refused when one won't do."""
    line = apply_kit.tailor_line()
    for name, will_do, says in (
            ("limit", lambda v: _some(v, 500), "The most to keep ready is a whole number from 1 to 500. Leave it empty for no limit."),
            ("min_score", lambda v: type(v) in (int, float) and 0 <= v <= 5, f"The score is a number from {line:g} to 5."),
            ("per_employer", lambda v: _some(v, 100), "The most at one employer is a whole number from 1 to 100. Leave it empty for no limit.")):
        if name in values and not will_do(values[name]):
            raise Refused(says)
    if set(values) - {"limit", "min_score", "per_employer"}:
        raise Refused("This page is out of date. Reload it first.")
    return values


def _saved() -> dict:
    """What they set on the board. What can't be read, or won't do, isn't set: nothing here sends anything."""
    with contextlib.suppress(Refused):
        return _checked(applications._read(applications.DIR / SETTINGS) or {})
    return {}


def settings() -> dict:
    """How much is kept ready: `limit`, `min_score` and `per_employer`, as the person set them
    on the board, else as this server has them. None is no limit. Below the tailoring line
    no résumé or letter is written, so no role below it is got ready."""
    limit = env_int(LIMIT_ENV, DEFAULT_LIMIT)
    out = {"limit": limit if limit > 0 else None, "min_score": 0, "per_employer": PER_EMPLOYER, **_saved()}
    return {**out, "min_score": max(out["min_score"], apply_kit.tailor_line())}


def forms(places: int | None) -> int | None:
    """How many filled-in forms may wait for the person at once: what the search config says
    (`places`), else the limit set on the board, else 5. None is no limit."""
    return _saved().get("limit", apply_form.PER_DAY) if places is None else places


def set_settings(values: dict) -> dict:
    """Keep what they changed, all of it or, when one won't do, none (Refused)."""
    line = apply_kit.tailor_line()
    with applications.changing:
        now = _checked({**_saved(), **values})
        if values.get("min_score", line) < line:
            raise Refused(f"The score is a number from {line:g} to 5. Below {line:g} no résumé or cover letter is written for a role.")
        applications._write(applications.DIR / SETTINGS, now)
    return settings()


@dataclass
class Day:
    """What one run found and made. Counts and keys, no names."""
    ready: list[str] = field(default_factory=list)       # kit keys
    ask: list[str] = field(default_factory=list)
    new: int = 0             # of `ready`, how many were not ready last time
    closed: int = 0
    away: int = 0            # applications whose job turned out to be outside the places they search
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
    opened: bool = False     # did it work on any form today?
    bad: set[str] = field(default_factory=set)           # the forms it failed on
    resting: set[str] = field(default_factory=set)       # the forms that sit this run out
    failed_before: set[str] = field(default_factory=set) # those the form filler failed on in an earlier run
    wasted: int = 0          # in a row: the AI did answer, and what it wrote couldn't be used
    unbuilt: set[str] = field(default_factory=set)       # the roles, by kit key, whose kit couldn't be built today
    held: set[str] = field(default_factory=set)          # and those under way as applications
    last: set[str] = field(default_factory=set)          # and in the last run, if they were enough to stop it
    rested: bool = False     # did a form that would have been opened sit this run out?
    auto: dict = field(default_factory=dict)             # Auto's settings, while it is on and may send any
    daily: int = 0           # how many go by themselves in a day
    going: list[str] = field(default_factory=list)       # applications that go by themselves
    written: int = 0         # kits built today for one that may go by itself
    runs: int = 1            # how many of these runs one of those is under way for, with the time to look at it first
    began: float = field(default_factory=lambda: time.monotonic())
    left: bool = False       # were roles left for the next run, for want of time?

    @property
    def late(self) -> bool:
        return time.monotonic() - self.began > RUN_FOR

    @property
    def broke(self) -> bool:
        return self.in_a_row >= MAX_FAILURES

    @property
    def place(self) -> bool:
        """May one more wait for the person?"""
        return len(self.waiting) + self.others < self.forms

    @property
    def alone(self) -> int:
        """How many that go by themselves may be under way at once."""
        return min(self.runs * self.daily, self.auto["per_week"]) if self.auto else 0

    @property
    def writes(self) -> bool:
        """May an AI write for one more that goes by itself? A few over, for those whose
        writing turns out to need the person after all."""
        return len(self.going) < self.alone and self.written < self.alone + SPARE

    @property
    def room(self) -> bool:
        """May one more form be opened? With Auto on, until as many go by themselves as may
        in a day and the rest have filled the places."""
        return (self.forms > 0 and min(len(self.waiting) + self.others, self.forms) + len(self.going) < self.forms + self.alone
                and self.read < 2 * (self.forms + (max(self.forms, self.daily) if self.auto else 0)))

    def could(self, form: str) -> bool:
        """Is this form to be tried today, if there is time?"""
        return bool(form and self.forms) and not self.trouble and self.missed < MAX_FAILURES and form not in self.resting

    def fills(self, form: str) -> bool:
        return self.could(form) and not self.late

    def miss(self, form: str, why: str) -> None:
        """The form filler failed on this form. A fault that isn't the form's own ends the
        forms for today, and is nothing for it to sit out."""
        if applications.stopped():               # by the person, while this ran
            self.forms, self.trouble = 0, STOPPED
        elif why == applications.BUSY:           # the person is sending some, which is no fault at all
            self.trouble = BUSY
        elif apply_form.filler_down(why):
            self.missed = MAX_FAILURES
        else:                                    # one that failed before says nothing new of the form filler
            self.missed += form not in self.failed_before
            self.bad.add(form)

    @property
    def down(self) -> bool:
        """Does the form filler itself seem to fail? Also when all it was tried on failed before."""
        return self.missed >= MAX_FAILURES or len(self.bad) >= MAX_FAILURES and not self.opened

    @property
    def nothing_new(self) -> bool:
        """Were roles there to prepare that couldn't be?"""
        return self.broke or self.trouble == UNREADABLE or bool(self.failed) and not (self.ready or self.waiting or self.going)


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

    def __init__(self, per_employer: int) -> None:
        self.per_employer = per_employer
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
        return self.employers[_names(company, "")[0]] >= self.per_employer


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
        applications.auto()                      # its never-apply list counts whether or not Auto is on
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
    if trouble == BLOCKED:
        return 0, trouble
    most = forms(apply_form.read_rules().places)
    return NO_LIMIT if most is None else most, trouble


def _in_hand(rows: list[dict], never, day: Day) -> list[tuple[dict, dict]]:
    """(row, application) for each one under way whose role is still open and in reach, best
    first, and those with no place to wait yet after the others."""
    out, day.away = {}, 0
    for app in application_card.records():       # of two for one row, the one that counts comes last
        if app["state"] in (OPEN, FILLED_IN, APPROVED, SENDING, CODE) and not apply_form.on_never_list(app, never):
            with contextlib.suppress(Refused):
                row = apply_form._on_board(rows, app)
                if row.get("status_canonical") != "Evaluated" or never_apply.matches(row["company"], never):
                    continue
                if applications.out_of_reach(app, row):
                    day.away += not app.get("parked")
                else:
                    out[row["num"]] = row, app
    return sorted(out.values(), key=lambda pair: (bool(pair[1].get("parked")), -(pair[0].get("score_value") or 0)))


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _whom_to_ask(co: Path, jobs: list, asked: dict, most: int) -> list:
    """The roles whose employer is looked up today: those whose own link is no form that
    is known and that have no recent answer, best first among the ones never asked about
    and then the ones asked longest ago, so that each has its turn."""
    waiting = [job for job in jobs if not apply_form.id_in(job.url, job.company)
               and not employer_posting.saved(co, job, days=employer_posting.FRESH_DAYS)]
    return sorted(waiting, key=lambda job: asked.get(kit_files.kit_key(job.url, job.role), ""))[:most]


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


def _counted(co: Path, row: dict, app: dict, day: Day, *, new: bool, ours: bool = True) -> bool:
    """Count one that is under way: it goes by itself, waits for the person, or is at
    neither. False for one that couldn't be filled in: its role is a packet. One they kept
    back from Auto takes a place, and they aren't told that it waits. `ours` is whether
    nobody else is getting it ready now."""
    waits = notices.waits(app, _left(co, row, app))
    if app["state"] == FILLED_IN and day.auto and auto_apply.why_not(co, app, row, day.auto) in ("", *auto_apply._FOR_NOW):
        day.going.append(app["id"])
    elif waits and not (day.auto and app.get("yours")):
        day.waiting.append(app["id"])
        day.made += new
    elif not waits and (app["state"] == BY_HAND or app["state"] == OPEN and ours):
        return False
    else:
        day.others += 1
    return True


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
        day.missed, day.opened = 0, True
        day.barred += app["why"] == form_runner.WHY["hidden_check"]
    return app


def _changed(co: Path, row: dict, app: dict, day: Day) -> bool:
    """Is one that has its files to be done again? With Auto on also when an answer or a
    rule has changed since it was filled in, or it would wait for the person for good,
    which one they kept for themselves does anyway."""
    if day.auto and app["state"] == FILLED_IN and not app.get("yours"):
        return apply_form.look_again(co, row, app)[2]
    return apply_form.outdated(co, row, apply_form.job_for_row(row), app, only_files=True)


def _fill(co: Path, row: dict, app: dict, day: Day, *, owner: bool, opened: bool = False, since: str = "", ai: str = "") -> dict:
    """Put the kit in and fill the form in, as far as that goes without the person. The
    kit is current. One somebody else has just changed is left as they have it. `opened`
    is whether its form was read just now, which shows that the form filler works. `since`
    is the stamp of one that is to go by itself, with the person's own résumé and no kit, or
    with `ai`, the stamp of the person's tick for it, with what an AI wrote."""
    try:
        if not app["kit"] or bool(app.get("with_ai")) != bool(ai) or _changed(co, row, app, day):
            app = (apply_form.for_auto(co, row, app, since, ai, owner=owner, wait=TURN) if since else
                   apply_form.with_kit(co, row, app, owner=owner, wait=TURN))
        if app["state"] == OPEN and not _left(co, row, app):
            app, opened = apply_form.fill_in(co, app, wait=TURN), True
            day.filled += app["state"] == FILLED_IN
        if opened:
            day.missed, day.opened = 0, True
    except Refused as exc:
        print(f"[form] {exc}")
        now = applications.load(app["id"])       # as it is on record, not as this left it
        if now.get("rev") == app.get("rev") or applications.stopped() or str(exc) == applications.BUSY:
            day.miss(app["id"], str(exc))        # else the person has just approved it, say
        app = now
    return app


def _alone(co: Path, row: dict, app: dict, day: Day, *, owner: bool, **ai) -> bool:
    """May this one go by itself once it is filled in? With Auto on, when neither the role
    nor anything in the form is left to the person, and it isn't one they started, nor one
    that waited for them. (One that was held back and still has its old stamp is done again
    under that, and is held back by it.)"""
    if (not day.auto or any(app.get(k) for k in ("yours", "theirs", "tries")) or not app.get("auto") and applications.waited(app, day.auto)
            or auto_apply.unfit(co, app, row, day.auto)):
        return False
    with contextlib.suppress(Refused):           # which filling it in says too
        return apply_form.needs_nobody(co, row, app, owner=owner, **ai)
    return False


def _for_an_ai(co: Path, row: dict, app: dict, day: Day, *, owner: bool) -> bool:
    """Might this one go by itself with what an AI wrote, or would once there is a kit,
    which costs?"""
    return bool(day.auto) and day.auto["ai_writing"] and _alone(co, row, app, day, owner=owner, ai=True,
                                                                due=apply_kit.due(co, row, check=True))


def _park(app: dict) -> dict:
    """Leave one that was read for another day, with nothing in it."""
    if not app.get("parked"):
        app.update(kit=False, auto="", with_ai="", parked=True)
        with contextlib.suppress(Refused):       # somebody else has just changed it
            applications.save(app, OPEN)
    return app


def _by_itself(co: Path, root: Path, row: dict, app: dict, key: str, day: Day, *, owner: bool, stuck: bool,
               opened: bool = False) -> tuple[dict, bool]:
    """Auto's part of getting one ready. (the application, whether it is now to be got ready
    with its kit, as one that needs the person is). One that needs nobody is filled in here,
    with no kit. One that needs them is `parked` while there is no place for it to wait, or
    no kit to be had (`stuck`). One got ready to go by itself keeps its stamp when it is done
    again, so an old one still waits for the person after Auto was switched off and on, and
    keeps their own résumé when they keep it for themselves."""
    stamp = app.get("auto")
    if not stamp and (not day.auto or app["kit"] and not auto_apply.may_take(app, day.auto)):
        return app, True
    if stamp and app.get("yours"):
        if app.get("with_ai"):                   # theirs to read, so with a new kit once it is out of date
            return app, _changed(co, row, app, day)
        return _fill(co, row, app, day, owner=owner, since=stamp), False
    if app["state"] == FILLED_IN and not _changed(co, row, app, day):
        return app, False
    if day.writes and not stuck and not _stuck(co, row, key, day, first=True, check=True) and _for_an_ai(co, row, app, day, owner=owner):
        day.written += apply_kit.would_spend(co, row, check=True)
        stuck = not _kit(co, root, row, key, day, owner=owner, check=True) and apply_kit.would_spend(co, row)
        if _alone(co, row, app, day, owner=owner, ai=True):
            app = _fill(co, row, app, day, owner=owner, opened=opened, since=stamp or day.auto["since"],
                        ai=app.get("with_ai") or day.auto["ai_since"])
            if app["state"] != OPEN or not _left(co, row, app):
                return app, False
    if app["kit"] and not stamp and not app.get("auto"):
        return app, True
    if _alone(co, row, app, day, owner=owner):
        app = _fill(co, row, app, day, owner=owner, opened=opened, since=stamp or day.auto["since"])
        if app["state"] != OPEN or not _left(co, row, app):
            return app, False
    if day.auto and (stuck or not day.place):
        return _park(app), False
    return {**app, "kit": False}, True


def _finish(co: Path, root: Path, hand: list[tuple[dict, dict]], taken: _Taken, day: Day, *, line: float, owner: bool) -> None:
    """Take the applications already under way as far as they go without the person, and
    count those that wait for them. One the board or a terminal is at is left alone, and
    one whose form can't be filled in today is a packet, and takes no other's place. A parked
    one under the score `line`, or one too many at its employer, gets no place."""
    applied = set(taken.openings)
    for row, app in hand:
        job = apply_form.job_for_row(row)
        key, new = kit_files.kit_key(job.url, job.role), not app["kit"]
        if applied & {_names(app["company"], app["role"]), app["id"]}:
            continue                             # on another board meanwhile
        try:
            print(f"── {app['company']} — {app['role']} ({app['id']}, {app['state']})")
            ours = app["state"] in (OPEN, FILLED_IN) and (app["kit"] or app.get("parked") or applications.age(app) > CUT_SHORT)
            out = not app.get("theirs") and (job.score < line or taken.full(app["company"]))
            if app.get("parked") and (out or not day.place and not _alone(co, row, app, day, owner=owner)
                                          and not (day.writes and _for_an_ai(co, row, app, day, owner=owner))):
                continue                         # it stays where it is, and its posting needn't be asked for
            if day.forms and app["state"] in (OPEN, FILLED_IN) and _closed(co, job):
                day.closed += 1
                taken.done.add(key)
                continue
            if ours and day.fills(app["id"]):
                stuck = _stuck(co, row, key, day)
                app, kit = _by_itself(co, root, row, app, key, day, owner=owner, stuck=stuck)
                if kit and not stuck and _kit(co, root, row, key, day, owner=owner):
                    app = _fill(co, row, app, day, owner=owner)
                countries.mark(co, [row])        # building the kit asks the employer too
                if applications.out_of_reach(app, row):
                    day.away += 1
                    continue
            elif ours and day.late and day.could(app["id"]):
                day.left |= (bool(app.get("parked")) or _changed(co, row, app, day) or app["state"] == OPEN and not _left(co, row, app)
                             or bool(app["kit"] and not app.get("auto") and apply_kit.would_spend(co, row)))
            if not _counted(co, row, app, day, new=new, ours=ours):
                continue
            day.held.add(key)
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
    own = [r for r in rows if apply_form.is_for(app, r)]
    return any(r.get("status_canonical") == "SKIP" or r.get("status_canonical") == "Evaluated" and not applications.out_of_reach(app, r) for r in own), None


# ── the day's run ────────────────────────────────────────────────────────────

def _load(co: Path) -> dict:
    try:
        saved = json.loads((co / PACKETS_JSON).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def _stuck(co: Path, row: dict, key: str, day: Day, *, first: bool = False, check: bool = False) -> bool:
    """Does this role need a kit that isn't to be tried now? The AI is down, it was paid
    for today already, there is no time left today, or nothing it writes can be used. Or it was one of those that stopped
    the last run, which is no reason once the others have had their turn, or for one that
    goes `first` all the same."""
    return ((day.broke or day.wasted >= MOST_WASTED or day.late or key in day.unbuilt or key in day.last and not first)
            and apply_kit.would_spend(co, row, check=check))


def _kit(co: Path, root: Path, row: dict, key: str, day: Day, *, owner: bool, check: bool = False) -> bool:
    """Build this role's kit unless it is current. Whether it is complete now. A résumé that
    came out too long, say, says nothing of the next role's: the AI did answer. `check`
    has what was written checked as well, for one that may go unread. A kit that lacks
    only that is none that failed."""
    written = answered = False
    try:
        if not apply_kit.would_spend(co, row, check=check):
            return True
        if key in day.unbuilt:                   # paid for today already
            return False
        apply_kit.build(co, root, row, hosted=owner, public_only=owner, check=check,
                        spend=lambda *paid: print("[spend] feature=packets", *paid))
        done = not apply_kit.would_spend(co, row, check=check)
        written = done or check and not apply_kit.would_spend(co, row)
        answered = written or bool(apply_kit.unusable(co, key))
    except Exception:                            # noqa: BLE001 - counted, and the next role goes on
        traceback.print_exc()
        done = False
    day.in_a_row = 0 if answered else day.in_a_row + 1
    day.wasted = 0 if written else day.wasted + answered
    if not written:
        day.failed += 1
        day.unbuilt.add(key)
    return done


def gather(co: Path, root: Path, day: Day, *, limit: int, owner: bool, min_score: float | None = None,
           per_employer: int = PER_EMPLOYER) -> Day:
    """Get up to `limit` kits and `day.forms` applications ready, for roles scored `min_score`
    or more (the tailoring line when None), and record the kits as they are done."""
    last = _load(co)
    was_ready, failed, asked = last.get(READY) or [], last.get(FAILED) or {}, last.get(ASKED) or {}
    unbuilt, said = last.get(UNBUILT) or [], last.get(SAID, was_ready)
    day.last = set(unbuilt if len(unbuilt) >= MAX_FAILURES else [])
    day.resting = {form for form, (_, left) in failed.items() if left > 0}
    day.failed_before = set(failed)
    rows = state_sync.board_rows(co / "data" / "applications.md")
    line = apply_kit.tailor_line() if min_score is None else min_score
    pairs = candidates(rows, role_select.select(co, min_score=line))
    auto = applications.auto()
    never, taken = [*never_apply.listed(root=search_config.ROOT), *auto["never"]], _Taken(per_employer)
    pairs = [(row, job) for row, job in pairs if not never_apply.matches(job.company, never)]
    if auto["on"] and day.forms and min(daily := auto_apply._day(auto), auto["per_week"]):
        day.auto, day.daily, now = auto, daily, applications._now()
        opens = auto_apply._opening(now, auto["hours"])
        day.runs += (auto_apply._opening(opens + timedelta(minutes=auto["hold_minutes"]), auto["hours"]) - now).days
        apply_kit._render_base(root)             # their own résumé, where it is a Markdown file: no kit does it here
    for r in rows:
        if r.get("status_canonical") not in _NOT_APPLIED:
            job = role_select.job_for_row(r)
            taken.add(r.get("company", ""), r.get("role", ""), apply_form.form_of(co, job) if job else "")
    for app in application_card.records():
        if app["state"] in (APPLIED, UNCONFIRMED):
            taken.add(app["company"], app["role"], app["id"])
    hand = _in_hand(rows, never, day)
    if day.forms:
        keys = {kit_files.kit_key(job.url, job.role): job for _, job in pairs}
        ask = _whom_to_ask(co, [job for _, job in pairs], asked, min(max(LOOKUPS, limit), MOST_LOOKUPS))
        # What is on the list at a known form is asked about too: nothing else says that it has closed.
        theirs = {app["id"] for app in application_card.records() if application_card._tag(app) == BY_HAND}
        listed = [job for key, job in keys.items() if (form := apply_form.id_in(job.url, job.company))
                  and (key in was_ready or form in theirs)]
        # Of the parked, which come last, only those that may get a place today.
        soon = hand[:sum(not app.get("parked") for _, app in hand) + day.forms]
        _look_up(co, [*(apply_form.job_for_row(r) for r, _ in soon), *listed, *ask], owner=owner)
        countries.mark(co, rows)                 # by what was just found
        pairs, hand = [(row, job) for row, job in pairs if not row["area"]], _in_hand(rows, never, day)
        # An answer that couldn't be kept is remembered here, or it would be asked for every day.
        now = _utc()
        asked = {key: now if job in ask else asked[key] for key, job in keys.items() if job in ask or key in asked}
    _finish(co, root, hand, taken, day, line=line, owner=owner)
    # The kits that stopped the last run wait for the others, or they would stop every run.
    # One on the list keeps its place there, and is tried every other run. So do those the AI
    # answered for in vain, where there are a few, and of them the one tried longest ago is first.
    last_try = {key: at for _, job in pairs if (key := kit_files.kit_key(job.url, job.role)) not in was_ready
                and (at := apply_kit.unusable(co, key))}

    def turn(pair) -> tuple[bool, str]:
        key = kit_files.kit_key(pair[1].url, pair[1].role)
        at = last_try.get(key, "") if len(last_try) >= MAX_FAILURES else ""
        return key in day.last - set(was_ready) or bool(at), at
    pairs.sort(key=turn)
    order = [kit_files.kit_key(job.url, job.role) for _, job in pairs]

    def record(done: int | None = None) -> None:
        """Write the list: after `done` of the roles, with those of the last list whose turn is still to
        come, so that one cut short loses nothing, and which ones the person has been told of. At the
        end, with what the next run is to know."""
        rest = set() if done is None else set(order[done:]) - {*day.ready, *day.ask}
        atomic_write_text(co / PACKETS_JSON, json.dumps(
            {"made_at": datetime.now().isoformat(timespec="seconds"), READY: day.ready + [k for k in was_ready if k in rest],
             ASK: day.ask + [k for k in last.get(ASK) or [] if k in rest], ASKED: asked,
             **({FAILED: _sit_out(failed, day), UNBUILT: sorted(day.unbuilt)} if done is None else
                {FAILED: failed, UNBUILT: unbuilt, SAID: said})}, indent=1) + "\n")
    for done, ((row, job), key) in enumerate(zip(pairs, order), 1):
        full = len(day.ready) >= limit
        if full and not day.room:
            break
        if key in taken.done or taken.full(job.company) or taken.has(job.company, job.role):     # one posted twice is one job
            continue
        try:
            _one(co, root, row, job, key, rows, never, taken, day, full=full, keep=key in was_ready, owner=owner)
            if day.ready[-1:] == [key] or day.ask[-1:] == [key]:
                record(done)
        except Exception:                        # noqa: BLE001 - one bad role must not cost the day
            traceback.print_exc()
            day.failed += 1
            day.in_a_row += 1
    day.new = len(set(day.ready) - set(said))
    record()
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
    could = (app is None and day.room and day.could(form)
             and bool(row.get("report_num")) and bool(apply_form.address(co, job)))          # the board opens it by its report
    try_form = could and not day.late and (day.auto or not stuck)
    if leave or full and not try_form:
        day.left |= not leave and could and day.late
        return
    print(f"── {job.company} — {job.role} ({key})")
    if apply_kit._ask_first(co, job):
        if not full:
            day.ask.append(key)
        return
    day.left |= (stuck or could) and day.late
    if stuck and not keep and not try_form:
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
    if day.auto and not by_hand:
        app, kit = _by_itself(co, root, row, app, key, day, owner=owner, stuck=stuck, opened=True)
        if not kit and _counted(co, row, app, day, new=True):
            day.held.add(key)
            taken.add(job.company, job.role, app["id"])
            return
        by_hand = not kit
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
    countries.mark(co, [row])                    # building the kit asks the employer too
    if row["area"]:
        return
    if built and not by_hand:
        app = _fill(co, row, app, day, owner=owner, opened=True)
        if _counted(co, row, app, day, new=True):            # they may have approved it meanwhile, say
            taken.add(job.company, job.role, app["id"])
            return
    if by_hand and _on_record(co, row, rows, never)[0]:      # filled in on the board while its kit was built
        taken.add(job.company, job.role, form)
    elif not full:
        day.ready.append(key)
        taken.add(job.company, job.role, form)


def has_run(career_ops) -> bool:
    """Does the daily run get roles ready here?"""
    return (Path(career_ops) / PACKETS_JSON).exists()


def flag(career_ops, rows: list[dict]) -> None:
    """Set `packet` on each row: "ready", "ask" (find out who the employer is first)
    or "". Only a role still Evaluated has one, so one marked Applied or
    skipped leaves the list at once."""
    saved = _load(Path(career_ops))
    kinds = {key: kind for kind in (ASK, READY) for key in saved.get(kind) or [] if isinstance(key, str)}
    for row in rows:
        row["packet"] = ""
        if not kinds or row.get("status_canonical") != "Evaluated" or row.get("area"):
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
        what = "search settings"
        try:
            applications.auto()                  # its never-apply list counts here as well
        except Refused:
            what = "settings for Auto"
        return "\n".join(filter(None, (f"Your {what} can't be read, so nothing was got ready today." + _why(),
                                       notices.link("#ready"))))
    if day.trouble == STOPPED:
        lines.append(f"Applications are stopped, so no {'more ' if day.filled else ''}forms were filled in.")
    elif day.forms and waiting:
        full = not day.made and waiting + day.others >= day.forms and not day.auto
        lines.append(_are(waiting, "application", "applications") + " waiting for you"
                     + (", so no new ones were filled in." if full else "."))
    if day.trouble != STOPPED and (n := len(day.going)):
        lines.append(_are(n, "application", "applications") + f" ready to go by {'themselves' if n > 1 else 'itself'}, as your limits allow.")
    if day.trouble == BUSY:
        lines.append(f"The board was busy with other applications, so no {'more ' if day.filled else ''}forms were filled in today.")
    elif day.trouble == BLOCKED or day.down or day.bad and not (waiting or day.going):
        lines.append(f"{'Some forms' if day.filled else 'Forms'} couldn't be filled in today." + _why())
    elif day.barred and day.barred == day.read:
        lines.append("The forms opened today check for bots out of sight, and your settings leave those to you."
                     + (" To have them sent from the board, ask whoever runs this server." if hosted.owner_mode()
                        else " The setting is hidden_check, under applications."))
    elif day.forms and day.rested and not (day.read or waiting or day.others or day.going):
        lines.append("Forms couldn't be filled in lately, so none was tried today. They are tried again within a few days.")
    if ready := len(day.ready):
        fresh = "" if day.new == ready else f", {day.new} of them new" if day.new else ", none of them new"
        lines.append(_are(ready, "role", "roles") + f" ready to apply to by hand{fresh}.")
    if day.left:
        lines.append("There wasn't time today for all of them. The next run carries on.")
    if day.nothing_new:
        lines.append("New ones couldn't be prepared today." + _why())
    elif (n := day.failed - len(day.unbuilt & {*day.ready, *day.held})) > 0:
        lines.append(f"{n} role{'s' if n > 1 else ''} couldn't be got ready today. The next run tries again.")
    if ask := len(day.ask):
        lines.append(f"{ask} role{'s need' if ask != 1 else ' needs'} a decision from you first.")
    return "\n".join(filter(None, (*lines, notices.link("#ready")))) if lines else ""


def news(co: Path, waiting: list[str]) -> list[tuple[str, str, str, str]]:
    """What there is to say of each application, for notices.tell: how one ended, unless
    they have moved its role on, and that one of `waiting`, the best first, waits for them."""
    out = []
    rows = state_sync.board_rows(co / "data" / "applications.md") if applications.names() else []
    place = {app_id: n for n, app_id in enumerate(waiting, 1)}
    for app in sorted(application_card.records(), key=lambda app: place.get(app["id"], 0)):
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


def run(co: Path, root: Path, *, limit: int, owner: bool, notify: bool = True, urlopen=None, **how) -> int:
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
                gather(co, root, day, limit=limit, owner=owner, **how)
            say = news(co, day.waiting if day.forms else []) if notify else []
        except Exception:                        # noqa: BLE001 - into the log, since it can name things
            traceback.print_exc()
            day.in_a_row = MAX_FAILURES
    if gap:
        _log(gap.message)
    _log(f"{len(day.ready)} ready ({day.new} new), {len(day.waiting)} applications waiting ({day.made} new), "
         + (f"{len(day.going)} going by themselves, " if day.auto else "") +
         f"{len(day.ask)} to decide on, {day.closed} closed, " + (f"{day.away} outside the places searched, " if day.away else "") + f"{day.failed} failed"
         + (", and more for the next run, as this one ran out of time" if day.left else "") + f"; details in {path}")
    if notify:
        counted = bool(text := message(day)) and notices.send(text, urlopen=urlopen)
        waiting = 0
        for each in say:
            waiting += each[1] == notices.WAITING
            if each[1] == notices.WAITING and waiting > OWN_MESSAGES:
                if counted:                      # by the day's message, which is enough of them for one day
                    applications.keep_told(each[0], each[1])
                continue
            time.sleep(1)                        # Discord takes a few at a time
            notices.tell(*each, urlopen=urlopen)
    # A form filler that is down is for whoever runs the timer to hear of too.
    return 1 if day.nothing_new or day.trouble == BLOCKED or day.down else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pipeline.packets", description=__doc__.splitlines()[0])
    ap.add_argument("--limit", type=int, default=None,
                    help=f"how many to have ready, 0 for no limit (as set on the board, else env {LIMIT_ENV}, else {DEFAULT_LIMIT})")
    ap.add_argument("--min-score", type=float, default=None, help="only roles scored at least this (never below the tailoring line)")
    ap.add_argument("--per-employer", type=int, default=None, help=f"the most at one employer, 0 for no limit (default {PER_EMPLOYER})")
    ap.add_argument("--no-send", action="store_true", help="get them ready and send no message")
    args = ap.parse_args(argv)
    hosted.load_board_dotenv(ROOT)
    how = settings()
    most = {name: how[name] if given is None else max(0, given) for name, given in
            (("limit", args.limit), ("per_employer", args.per_employer))}
    line = how["min_score"] if args.min_score is None else max(args.min_score, apply_kit.tailor_line())
    return run(hosted.career_ops_dir(ROOT), ROOT, limit=most["limit"] or NO_LIMIT, min_score=line,
               per_employer=most["per_employer"] or NO_LIMIT, owner=hosted.owner_mode(), notify=not args.no_send)


if __name__ == "__main__":
    line_buffer_stdout()
    raise SystemExit(main())
