"""A lasting record of every application the form filler prepares or sends, and the
limits on sending one.

Each has a folder under output/applications/, named by the employer's posting and not
by the row on the board, so a role found on two boards is still one application. It
holds application.json (the questions, the answers, what was approved and how it
ended), the files that are sent, and a picture of the form before and after.

- **Sent once, whatever happens.** A file that can only be made once (`SENT`) is on the
  disk before the form filler is told to go, and nothing is sent for an application that
  has one, whatever its record says. One left at `sending` by a crash is `unconfirmed`:
  nobody here can say whether it arrived. While its record says `code`, the employer's
  site has refused it until it is told the code it emailed the person, so it hasn't; it
  is `sending` again before the code is handed over. One that ended before any code was
  given (`wanted_a_code`) is the only kind that may start again, when the person asks
  and says that no confirmation has come.
- **What was approved is what is sent.** `approve` keeps a digest of the form, the
  answers, the files and everything agreed to; `begin` refuses when it differs now. The
  yes is the person's, or Auto's where they switched Auto on (pipeline/auto_apply.py), and
  the record says which (`by`).
- **Two windows can't undo each other.** Each save is of the record as it was last read
  (`rev`); one from before another window's change is refused, and `changing` is held
  around a read, a change and a save in this process.
- **The switch.** While output/applications/STOP is there, nothing is filled in or sent.
  Throwing it takes back every yes that hasn't gone, so switching back on sends nothing.
- **Auto's settings** are here too (`auto`, `set_auto`), and nowhere else: a search config
  is copied between computers, and two copies with Auto on would each apply.
- **A record that can't be read stops all sending**, since it may be the one that
  counts towards the day's limit.

The person's own answers are in here, self-identification among them if they saved any
(`SELF_ID`). Nothing in this folder is ever part of an AI prompt, and the start-over
reset leaves it alone: it is what stops a second application."""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from pipeline import form_runner
from pipeline._batch_common import acquire_process_lock, process_lock_active, refresh_process_lock, release_process_lock
from pipeline.hosted import owner_mode

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "output" / "applications"
RECORD, SENT, STOP, LOCK, SELF_ID = "application.json", "SENT", "STOP", ".lock", "self-identification.json"
TOLD = "TOLD"                    # the last thing the person was sent a message about (pipeline/notices.py)
AUTO = "auto.json"
BY_AUTO = "auto"                 # whose yes it was, on the record and in its history: the person's own says nothing

OPEN = "open"                    # waiting for answers only the person has
READY = "ready"                  # filled in, and waiting for a yes: theirs, or Auto's
APPROVED = "approved"
SENDING = "sending"
CODE = "code"                    # refused by the employer's site until it is told the code it emailed the person
APPLIED = "applied"              # the employer's confirmation page was seen
UNCONFIRMED = "unconfirmed"      # it may have arrived
BY_HAND = "by hand"              # the form filler can't, and says why

_ID = re.compile(r"\A[a-z]+-\d+\Z")
CUT_OFF = "It was cut off while it was being sent."
CUT_OFF_WAITING = "It was cut off while it waited for the code from your email, so it wasn't sent."
BUSY = "Another application is being filled in. Try again in a few minutes."
STOPPED = "Applications are stopped. Nothing is filled in or sent until you switch them back on."
HELD_BACK = "It wasn't sent: applications were stopped. Approve it again to send it."
LOST = "It wasn't sent: the board stopped before its turn came. Approve it again to send it."
TOOK_BACK = "You took it back before it was sent."
ANSWERS_CHANGED = "You changed My answers before it was sent. Look at it again first."
AUTO_OFF = "Auto was switched off before it was sent."
UNREAD = "Part of it was written by AI, and you haven't read it."
AI_OFF = "Sending AI writing was switched off before it was sent."
PAUSED = "Auto is waiting. "       # what follows holds up every one of Auto's, and says nothing of this one
AT_LIMIT = "and the most in a day is"
ASK = " Ask whoever runs this server."
LONGEST_WAIT = 3600              # seconds an approved one waits for the ones ahead of it
_LOCK_AGE = form_runner.MAX_SECONDS + 300
_threads = threading.Lock()
changing = threading.RLock()     # held around reading a record, changing it and saving it


class Refused(Exception):
    """Something here says no. The message is for the person."""


def id_of(url: str) -> str:
    """The record's name for a form's address, or "" when the form filler knows no such form."""
    url = str(url or "").split("?")[0].split("#")[0].rstrip("/")
    return next((f"{site.name}-{m[1]}" for site in form_runner.SITES if (m := re.fullmatch(site.page, url))), "")


def folder(app_id: str) -> Path:
    if not _ID.match(app_id):
        raise ValueError("not an application's name")
    return DIR / app_id


def _patiently(do):
    """Windows won't replace a file while another program reads it, nor open one that is
    being replaced. That lasts a moment, and what a send came to has to be on record."""
    for _ in range(25):
        try:
            return do()
        except PermissionError:
            time.sleep(0.02)
    return do()


def _write(path: Path, data: dict) -> None:
    """On the disk, not only on its way there: a machine that goes down after "go"
    must come back knowing it."""
    DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.mkdir(exist_ok=True, mode=0o700)
    new = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.new")
    try:
        with open(new, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=1)
            out.flush()
            os.fsync(out.fileno())
        _patiently(lambda: os.replace(new, path))
    except BaseException:                        # a full disk, say: no half copy of the answers
        new.unlink(missing_ok=True)
        raise
    _on_disk(path.parent)


def _on_disk(folder_: Path) -> None:
    if os.name == "posix":
        at = os.open(folder_, os.O_RDONLY)
        try:
            os.fsync(at)
        finally:
            os.close(at)


def _named(path: Path) -> str:
    """A file here by a name anyone may be told: never where this computer keeps it."""
    return "output/applications/" + path.relative_to(DIR).as_posix()


def or_ask(here: str) -> str:
    """`here`, or whom to ask where the person has only the web page."""
    return ASK if owner_mode() else here


def _unreadable(path: Path) -> Refused:
    return Refused(f"{_named(path)} can't be read, so nothing is sent until it is put right." + or_ask(""))


def _read(path: Path) -> dict | None:
    try:
        with changing:                           # the board reads it all the time while it is sent
            text = _patiently(lambda: path.read_text(encoding="utf-8"))
        got = json.loads(text)
        if isinstance(got, dict):
            return got
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        pass
    raise _unreadable(path)


def load(app_id: str) -> dict | None:
    app = _read(folder(app_id) / RECORD)
    if app is not None and (app.get("id") != app_id or not isinstance(app.get("state"), str)):
        raise Refused(f"{_named(folder(app_id) / RECORD)} isn't a record of that application." + or_ask(""))
    if app is not None and not app.get("ref"):   # made before the board had a card for it
        # Of all that is in it, since anyone could work out a name made from the posting's id.
        ref = hashlib.sha256(json.dumps(app, sort_keys=True).encode()).hexdigest()[:16]
        app.update(ref=ref, kit=bool(app.get("files")))
    return app


def new(app_id: str) -> dict:
    """A record for an application nothing is known about yet. `ref` is its name in a
    link: the folder's own says which employer it is."""
    return {"id": app_id, "ref": secrets.token_hex(8), "given": {}, "agreed": [], "answers": {}, "blank": [],
            "approved": "", "files": {}, "kit": False}


def save(app: dict, state: str = "", why: str = "") -> dict:
    """Keep the record, moved on to `state` when one is given. Refused for a copy from
    before another window changed it or sent it. Once it was sent its record is the
    sender's alone, and always kept."""
    with changing:
        if not app.get("sent_at"):
            if app.pop("let_go", False):
                refuse_if_changed(app)
                at = folder(app["id"])
                (at / "sent.jpg").unlink(missing_ok=True)    # never beside what goes next
                (at / SENT).unlink(missing_ok=True)
                _on_disk(at)
            refuse_if_sent(app["id"])
            refuse_if_changed(app)
        elif _started_again(app):
            raise Refused("This application was started again in another window. Look at it there.")
        if state:
            app.update(state=state, why=why)
            more = {"by": app["by"]} if state == APPROVED and app.get("by") else {}
            if state == READY:                   # which `waited` goes by
                more = {"auto": app.get("auto") or "", "with_ai": app.get("with_ai") or ""}
            app.setdefault("history", []).append({"at": _now().isoformat(timespec="seconds"), "state": state, "why": why, **more})
        rev = app.get("rev", 0) + 1
        _write(folder(app["id"]) / RECORD, {**app, "rev": rev})
        app["rev"] = rev
        return app


def _started_again(app: dict) -> bool:
    """Is this the copy of a try that was let go since? A terminal left at its question, say."""
    try:
        return len((load(app["id"]) or app).get("tries", [])) != len(app.get("tries", []))
    except Refused:                              # how a send ended is kept, whatever else is wrong
        return False


def refuse_if_changed(app: dict) -> None:
    if ((load(app["id"]) or {}).get("rev", 0)) != app.get("rev", 0):
        raise Refused("This application was changed in another window. Look at it again first.")


def names() -> list[str]:
    return sorted(p.name for p in DIR.iterdir() if p.is_dir() and _ID.match(p.name)) if DIR.is_dir() else []


def everything() -> list[dict]:
    return [app for name in names() if (app := load(name))]


def _now() -> datetime:
    return datetime.now().astimezone()


def age(app: dict) -> float:
    """How many seconds ago the record last moved on."""
    return (_now() - datetime.fromisoformat(app["history"][-1]["at"])).total_seconds()


def told(app_id: str) -> str:
    try:
        return (folder(app_id) / TOLD).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ""


def keep_told(app_id: str, what: str) -> bool:
    """In a file of its own: a change to the record would undo what someone has open.
    Whether it was kept: they are told twice where it wasn't."""
    try:
        (folder(app_id) / TOLD).write_text(what, encoding="utf-8")
    except OSError:
        return False
    return True


# ── the switch and the limit ─────────────────────────────────────────────────

def stopped() -> bool:
    return (DIR / STOP).exists()


def stop() -> bool:
    """Throw the switch and take back every yes that hasn't gone. Whether one was already
    on its way, which nothing can call back."""
    DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    (DIR / STOP).touch()
    on_its_way = False
    with changing:                               # `begin` has it too: this comes before its check, or after SENT
        for name in names():
            with contextlib.suppress(Refused, OSError):
                app = load(name)
                if app and app["state"] == APPROVED and not sent_at(name):
                    withdraw(app, HELD_BACK)
                elif app and app["state"] in (APPROVED, SENDING):
                    # A service carries on without the board that asked, but not past its own clock.
                    on_its_way |= (_threads.locked() or held_elsewhere()
                                   or app["state"] == SENDING and age(app) < form_runner.MAX_SECONDS + 60)
    return on_its_way


def resume() -> None:
    """Switch applications back on. Auto starts afresh, so what it had got ready before
    waits for the person. Refused when its settings can't be read."""
    with changing:
        if stopped() and (settings := auto())["on"]:
            _write(DIR / AUTO, {**settings, "since": _since()})
        (DIR / STOP).unlink(missing_ok=True)


def refuse_if_stopped() -> None:
    if stopped():
        raise Refused(STOPPED)


def sent_at(app_id: str) -> str:
    """When the form filler was told to send this one, or ""."""
    path = folder(app_id) / SENT
    try:
        return path.read_text(encoding="utf-8") or "at an unknown time"
    except FileNotFoundError:
        return ""
    except (OSError, ValueError):
        raise _unreadable(path) from None


def sent_in(days: int) -> int:
    """How many were told to go in the last `days` days, today being one of them, however
    they ended. One with no time counts."""
    today = _now().date()
    first, last = ((today + timedelta(days=n)).isoformat() for n in (1 - days, 1))    # tomorrow's too: the time zone may have moved back
    return sum(at.startswith("at") or first <= at[:10] <= last for app in everything()
               for at in (sent_at(app["id"]) or app.get("sent_at") or "", *app.get("tries", [])) if at)


def sent_today() -> int:
    return sent_in(1)


def wanted_a_code(app: dict) -> bool:
    """Did the employer's site turn it away for want of the code it emails, and nobody gave
    one? Then it isn't there, unless the line dropped, the browser sent it a second time
    by itself and that was the answer we heard. So the person is asked whether they got a
    confirmation. After a code that is likelier, and it stays shut. So does one that was
    tried again and never got as far as asking for the code: it would end so each time."""
    states = [was["state"] for was in app.get("history") or []]
    last = states[len(states) - states[::-1].index(APPROVED):] if APPROVED in states else []
    return last == [SENDING, CODE, BY_HAND] or (
        last == [SENDING, BY_HAND] and app.get("why") == form_runner.WHY["code"] and not app.get("tries"))


def let_go(app: dict) -> None:
    """Have one that `wanted_a_code` start again, since the person asked for it. Its SENT
    goes as the record is next saved and no sooner, and the record keeps when it was tried.
    Every yes they gave was for that try."""
    if not wanted_a_code(app):
        refuse_if_sent(app["id"])
    app.update(tries=[*app.get("tries", []), app.pop("sent_at")], agreed=[], let_go=True)


def held_elsewhere() -> bool:
    """Is another process, a terminal's say, filling one in or sending it now?"""
    return process_lock_active(DIR / LOCK, max_age=_LOCK_AGE)


def still_here() -> None:
    """Keep the hold of `one_at_a_time` from looking abandoned."""
    refresh_process_lock(DIR / LOCK)


def _take_turn(wait: float, still_wanted) -> None:
    until = time.monotonic() + wait
    while True:
        if _threads.acquire(blocking=False):
            try:
                if acquire_process_lock(DIR / LOCK, max_age=_LOCK_AGE):
                    return
            except BaseException:
                _threads.release()
                raise
            _threads.release()
        if time.monotonic() >= until:
            raise Refused(BUSY)
        time.sleep(0.5)
        still_wanted()
        refuse_if_stopped()


@contextlib.contextmanager
def one_at_a_time(wait: float = 0, still_wanted=lambda: None):
    """Hold the folder: one form is filled in or sent at a time, on this whole machine.
    `wait` is how many seconds to wait for a turn, and `still_wanted` is asked meanwhile
    and raises once there is no point. A record with a `SENT` that doesn't
    say how it ended, and nobody holding it, was cut off."""
    DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    _take_turn(wait, still_wanted)
    try:
        _tell_cut_off()
        yield
    finally:
        try:
            release_process_lock(DIR / LOCK)
        finally:
            _threads.release()


def _tell_cut_off() -> None:
    """Every record that can be read is put right before one that can't stops the rest."""
    unreadable = None
    for name in names():
        try:
            app = load(name)
            if app and app["state"] not in (APPLIED, UNCONFIRMED, BY_HAND) and sent_at(name):
                app["sent_at"] = app.get("sent_at") or sent_at(name)
                save(app, *((BY_HAND, CUT_OFF_WAITING) if app["state"] == CODE else (UNCONFIRMED, CUT_OFF)))
        except (Refused, OSError) as exc:
            unreadable = unreadable or exc
    if unreadable:
        raise unreadable


def settle(wait: float = 0, *, by: str | None = None) -> None:
    """Put right what a board or a terminal that was shut down left behind: a send that
    was cut off (`one_at_a_time` does those), and a yes nobody is acting on any more,
    older than anyone waits for a turn. One given by `by` is taken back however new it is:
    who asks knows that nobody is acting on it."""
    if not names():
        return
    try:
        with one_at_a_time(wait):
            pass
    finally:
        with changing:
            for name in names():
                with contextlib.suppress(Refused, OSError):
                    app = load(name)
                    if app and app["state"] == APPROVED and (by and app.get("by") == by or age(app) > LONGEST_WAIT + form_runner.MAX_SECONDS):
                        withdraw(app, LOST)


# ── Auto's settings ──────────────────────────────────────────────────────────

def _whole(value, most: int) -> bool:
    return type(value) is int and 0 <= value <= most


# Each with its default, what will do for it, and what to say when something else is given.
_SETTINGS = {
    "on": (False, lambda v: type(v) is bool, "Auto is either on or off."),
    "since": ("", lambda v: isinstance(v, str), ""),
    "hold_minutes": (120, lambda v: _whole(v, 10080), "The minutes to wait are a whole number from 0 to 10080, which is a week."),
    "per_day": (3, lambda v: _whole(v, 50), "The most in a day is a whole number from 0 to 50."),
    "per_week": (10, lambda v: _whole(v, 200), "The most in 7 days is a whole number from 0 to 200."),
    "min_score": (4.5, lambda v: type(v) in (int, float) and 0 <= v <= 5, "The score is a number from 0 to 5."),
    "hours": ([9, 21], lambda v: isinstance(v, list) and len(v) == 2 and all(_whole(h, 24) for h in v) and v[0] < v[1],
              "The hours are two whole numbers from 0 to 24, the earlier one first."),
    "ai_writing": (False, lambda v: type(v) is bool, "Sending AI writing unread is either on or off."),
    "ai_since": ("", lambda v: isinstance(v, str), ""),
    "never": ([], lambda v: isinstance(v, list) and len(v) <= 200 and all(
        isinstance(n, str) and len(n) <= 100 and any(c.isalnum() for c in n) for n in v),
              "Write one employer's name to a line: at most 200 of them, each at most 100 letters long."),
}


def _checked(settings: dict) -> dict:
    """Every setting, with the default where there is none. Refused when one won't do."""
    out = {}
    for name, (default, will_do, says) in _SETTINGS.items():
        value = settings.get(name, copy.deepcopy(default))
        if name == "never" and isinstance(value, list) and all(isinstance(n, str) for n in value):
            value = list(dict.fromkeys(filter(None, map(str.strip, value))))
        if not will_do(value):
            raise Refused(says)
        out[name] = value
    return out


def auto() -> dict:
    """Auto's settings: `on`, `since` (which switch-on this is), `ai_writing` (may what an AI
    wrote go unread?), `ai_since` (and which tick that was), `hold_minutes`, `per_day`,
    `per_week`, `min_score`, `hours` and `never`, the employers the person added to the
    never-apply list there. Those count for every application, so when this can't be read
    none is sent, a yes of the person's own included."""
    try:
        settings = _checked(_read(DIR / AUTO) or {})
        return {**settings, "on": settings["on"] and bool(settings["since"]),     # on by hand is no switch-on
                "ai_writing": settings["ai_writing"] and bool(settings["ai_since"])}
    except Refused:
        raise Refused(f"Auto's settings ({_named(DIR / AUTO)}) can't be read, so nothing is sent, by Auto or by you, "
                      "until they are put right." + or_ask("")) from None


STAMPS = ("since", "ai_since")                   # no setting of theirs, and not shown on the page


def _since() -> str:
    """A name for this switch-on, which no earlier one had."""
    return f"{_now().isoformat(timespec='seconds')} {secrets.token_hex(4)}"


def set_auto(changes: dict) -> dict:
    """Keep the settings the person changed. Switching Auto on starts afresh: what was got
    ready before is not Auto's to send. So does ticking `ai_writing`, for what holds AI
    writing. Switching either off takes back each yes of Auto's that hasn't gone. Refused,
    with nothing kept, when a value won't do."""
    if set(changes) - (set(_SETTINGS) - {*STAMPS}):
        raise Refused("This page is out of date. Reload it first.")
    with changing:
        was = auto()
        now = _checked({**was, **changes})
        if now["on"] and not was["on"]:
            now["since"] = _since()
        elif not now["on"]:
            now["since"] = ""
        if now["ai_writing"] != was["ai_writing"]:
            now["ai_since"] = _since() if now["ai_writing"] else ""
        _write(DIR / AUTO, now)
        if was["on"] and not now["on"]:
            hold_approved(AUTO_OFF, by=BY_AUTO)
        elif was["ai_writing"] and not now["ai_writing"]:
            hold_approved(AI_OFF, by=BY_AUTO)
    return now


# ── approving and sending ────────────────────────────────────────────────────

def digest(app: dict) -> str:
    """Everything a yes covers, as one value."""
    covered = {k: app.get(k) for k in ("url", "seen", "answers", "blank", "added", "agreed", "files")}
    return hashlib.sha256(json.dumps(covered, sort_keys=True).encode()).hexdigest()


def out_of_reach(app: dict, row: dict) -> bool:
    """Is this one for a job outside the places the person searches, as is only known now?
    Not one they had a hand in: started, filled in, kept for themselves, answered or agreed
    to something in, or approved; nor one that was sent before. It then waits for nobody: it
    leaves the list and takes no place, and the row still opens it."""
    return (bool(row.get("area")) and app["state"] in (OPEN, READY, BY_HAND) and not app.get("theirs", True)
            and not any(app.get(k) for k in ("yours", "given", "touched", "sent_at", "tries"))
            and not any(a["text"] in app["agreed"] and not a.get("usual") for a in app["asks"])
            and not any(was["state"] == APPROVED and not was.get("by") for was in app.get("history") or []))


def unread(app: dict) -> list[str]:
    """The questions of a filled-in form, by their ids, whose answer or file an AI wrote and the
    person hasn't read: none once they have approved the form as it is now. A file whose record
    doesn't say who wrote it counts as the AI's."""
    if app.get("read") == digest(app):
        return []
    files, texts = app.get("files") or {}, app.get("unread") or []
    return [key for key, said in app["answers"].items()
            if key in texts or "file" in said and (files.get(said["file"]) or {}).get("ai", True)]


def waited(app: dict, settings: dict) -> bool:
    """Was it filled in once to wait for the person's yes, or held back since by switching Auto,
    or the tick for AI writing, off? Then it is theirs for good. The history says it, whatever
    has been cleared in the record, and one from before that was kept goes by what is there."""
    return any(was["state"] == READY and (
        not (stamp := was.get("auto", app.get("auto"))) or stamp != settings["since"]
        or bool(tick := was.get("with_ai", app.get("with_ai"))) and tick != settings["ai_since"]) for was in app.get("history") or [])


def approve(app: dict, shown: str, by: str = "") -> dict:
    """The person's yes to what they were shown (`digest` as it was then), or Auto's, with
    `by` saying so."""
    if app["state"] not in (READY, APPROVED) or shown != digest(app):
        raise Refused("The application has changed since you looked at it. Look at it again first.")
    if app["state"] == APPROVED:                 # the same yes again, which may be on its way already
        return app
    app.pop("by", None)
    app.update(approved=shown, **({"by": by} if by else {"read": shown}))
    return save(app, APPROVED)


def withdraw(app: dict, why: str = "") -> dict:
    """Take the yes back, for as long as it hasn't been sent."""
    refuse_if_sent(app["id"])
    app["approved"] = ""
    return save(app, READY, why) if app["state"] == APPROVED else app


def keep_back(app: dict) -> dict:
    """The person keeps this one for themselves: Auto never sends it, filled in again or
    not, and a yes that hasn't gone is taken back. Their own Approve still sends it."""
    refuse_if_sent(app["id"])
    app["yours"] = True
    return withdraw(app, TOOK_BACK) if app["state"] == APPROVED else save(app)


def hold_approved(why: str, by: str = "") -> None:
    """Take back every yes that hasn't been sent, or only those given `by` Auto."""
    with changing:
        for name in names():
            with contextlib.suppress(Refused, OSError):
                app = load(name)
                if app and app["state"] == APPROVED and by in ("", app.get("by")) and not sent_at(name):
                    withdraw(app, why)


def reopen(app: dict) -> dict:
    """Keep what the person has just changed. What was filled in or approved without it
    is to be filled in again."""
    refuse_if_sent(app["id"])
    app["approved"] = ""
    if app["state"] == OPEN:
        app["why"] = ""                          # which was about how it was before
    return save(app, OPEN if app["state"] in (READY, APPROVED) else "")


def refuse_if_sent(app_id: str) -> None:
    if at := sent_at(app_id):
        app = load(app_id) or {}
        if wanted_a_code(app):
            raise Refused(f"The employer's site turned this application away ({at[:10]}), as it wanted the code from "
                          "your email. It isn't sent again unless you ask for it: reload the page and press Try again.")
        how = "was sent" if app.get("state") == APPLIED else "may have been sent"
        raise Refused(f"This application {how} ({at[:10]}), so it isn't sent again.")


def refuse_if_full(per_day: int) -> None:
    if (n := sent_today()) >= per_day:
        raise Refused(f"{n} application{'s were' if n != 1 else ' was'} sent today, {AT_LIMIT} {per_day}.")


def begin(app: dict, per_day: int) -> dict:
    """Mark it `sending`, the last thing before the form filler is told to go. Refused
    unless it is approved as it stands, the switch is on and the day has room."""
    with changing:
        refuse_if_stopped()
        refuse_if_sent(app["id"])
        refuse_if_changed(app)
        if app["state"] != APPROVED or app.get("approved") != digest(app):
            raise Refused("This application hasn't been approved as it stands.")
        refuse_if_full(per_day)
        at = _now().isoformat(timespec="seconds")
        try:
            with open(folder(app["id"]) / SENT, "x", encoding="utf-8") as out:
                out.write(at)
                out.flush()
                os.fsync(out.fileno())
        except FileExistsError:
            refuse_if_sent(app["id"])
            raise
        _on_disk(folder(app["id"]))
        try:                                     # `changing` holds up no terminal: Stop may have been pressed there since
            refuse_if_stopped()
            refuse_if_changed(app)
        except Refused:
            (folder(app["id"]) / SENT).unlink()
            _on_disk(folder(app["id"]))
            raise
        app["sent_at"] = at
        return save(app, SENDING)
