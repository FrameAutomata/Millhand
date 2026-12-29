"""A lasting record of every application the form filler prepares or sends, and the
limits on sending one.

Each has a folder under output/applications/, named by the employer's posting and not
by the row on the board, so a role found on two boards is still one application. It
holds application.json (the questions, the answers, what was approved and how it
ended), the files that are sent, and a picture of the form before and after.

- **Sent once, whatever happens.** A file that can only be made once (`SENT`) is on the
  disk before the form filler is told to go, and nothing is sent for an application that
  has one, whatever its record says. One left at `sending` by a crash is `unconfirmed`:
  nobody here can say whether it arrived.
- **What was approved is what is sent.** `approve` keeps a digest of the form, the
  answers, the files and everything agreed to; `begin` refuses when it differs now.
- **The switch.** While output/applications/STOP is there, nothing is filled in or sent.
- **A record that can't be read stops all sending**, since it may be the one that
  counts towards the day's limit.

The person's own answers are in here, self-identification among them if they saved any
(`SELF_ID`). Nothing in this folder is ever part of an AI prompt, and the start-over
reset leaves it alone: it is what stops a second application."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path

from pipeline import form_runner
from pipeline._batch_common import acquire_process_lock, refresh_process_lock, release_process_lock

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "output" / "applications"
RECORD, SENT, STOP, LOCK, SELF_ID = "application.json", "SENT", "STOP", ".lock", "self-identification.json"

OPEN = "open"                    # waiting for answers only the person has
READY = "ready"                  # filled in, and waiting for their yes
APPROVED = "approved"
SENDING = "sending"
APPLIED = "applied"              # the employer's confirmation page was seen
UNCONFIRMED = "unconfirmed"      # it may have arrived
BY_HAND = "by hand"              # the form filler can't, and says why

_ID = re.compile(r"\A[a-z]+-\d+\Z")
_threads = threading.Lock()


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


def _write(path: Path, data: dict) -> None:
    """On the disk, not only on its way there: a machine that goes down after "go"
    must come back knowing it."""
    DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.mkdir(exist_ok=True, mode=0o700)
    new = path.with_name(f".{path.name}.new")
    with open(new, "w", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, indent=1)
        out.flush()
        os.fsync(out.fileno())
    os.replace(new, path)
    _on_disk(path.parent)


def _on_disk(folder_: Path) -> None:
    if os.name == "posix":
        at = os.open(folder_, os.O_RDONLY)
        try:
            os.fsync(at)
        finally:
            os.close(at)


def _read(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(got, dict):
            return got
    except (OSError, ValueError):
        pass
    raise Refused(f"{path} can't be read, so nothing is sent until it is put right.")


def load(app_id: str) -> dict | None:
    app = _read(folder(app_id) / RECORD)
    if app is not None and (app.get("id") != app_id or not isinstance(app.get("state"), str)):
        raise Refused(f"{folder(app_id) / RECORD} isn't a record of that application.")
    return app


def save(app: dict, state: str = "", why: str = "") -> dict:
    """Keep the record, moved on to `state` when one is given. Refused for a copy from
    before the application was sent, by another window say."""
    if not app.get("sent_at"):
        refuse_if_sent(app["id"])
    if state:
        app.update(state=state, why=why)
        app.setdefault("history", []).append({"at": _now().isoformat(timespec="seconds"), "state": state, "why": why})
    _write(folder(app["id"]) / RECORD, app)
    return app


def everything() -> list[dict]:
    names = sorted(p.name for p in DIR.iterdir() if p.is_dir() and _ID.match(p.name)) if DIR.is_dir() else []
    return [app for name in names if (app := load(name))]


def _now() -> datetime:
    return datetime.now().astimezone()


# ── the switch and the limit ─────────────────────────────────────────────────

def stopped() -> bool:
    return (DIR / STOP).exists()


def stop() -> None:
    DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    (DIR / STOP).touch()


def resume() -> None:
    (DIR / STOP).unlink(missing_ok=True)


def refuse_if_stopped() -> None:
    if stopped():
        raise Refused("Applications are stopped. Nothing is filled in or sent until you switch them back on.")


def sent_at(app_id: str) -> str:
    """When the form filler was told to send this one, or ""."""
    path = folder(app_id) / SENT
    try:
        return path.read_text(encoding="utf-8") or "at an unknown time"
    except FileNotFoundError:
        return ""
    except (OSError, ValueError):
        raise Refused(f"{path} can't be read, so nothing is sent until it is put right.") from None


def sent_today() -> int:
    """How many were told to go today, however they ended. One with no time counts."""
    today = _now().date().isoformat()
    return sum(at.startswith((today, "at")) for app in everything() if (at := sent_at(app["id"])))


def still_here() -> None:
    """Keep the hold of `one_at_a_time` from looking abandoned."""
    refresh_process_lock(DIR / LOCK)


@contextlib.contextmanager
def one_at_a_time():
    """Hold the folder: one form is filled in or sent at a time, on this whole machine.
    A record still `sending` with nobody holding it was cut off."""
    if not _threads.acquire(blocking=False):
        raise Refused("Another application is being filled in. Try again in a few minutes.")
    try:
        DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not acquire_process_lock(DIR / LOCK, max_age=form_runner.MAX_SECONDS + 300):
            raise Refused("Another application is being filled in. Try again in a few minutes.")
        try:
            for app in everything():
                if app["state"] == SENDING:
                    save(app, UNCONFIRMED, "It was cut off while it was being sent.")
            yield
        finally:
            release_process_lock(DIR / LOCK)
    finally:
        _threads.release()


# ── approving and sending ────────────────────────────────────────────────────

def digest(app: dict) -> str:
    """Everything a yes covers, as one value."""
    covered = {k: app.get(k) for k in ("url", "seen", "answers", "blank", "added", "agreed", "files")}
    return hashlib.sha256(json.dumps(covered, sort_keys=True).encode()).hexdigest()


def approve(app: dict, shown: str) -> dict:
    """The person's yes to what they were shown (`digest` as it was then)."""
    if app["state"] not in (READY, APPROVED) or shown != digest(app):
        raise Refused("The application has changed since you looked at it. Look at it again first.")
    app["approved"] = shown
    return save(app, APPROVED)


def refuse_if_sent(app_id: str) -> None:
    if at := sent_at(app_id):
        how = "was sent" if (load(app_id) or {}).get("state") == APPLIED else "may have been sent"
        raise Refused(f"This application {how} ({at[:10]}), so it isn't sent again.")


def begin(app: dict, per_day: int) -> dict:
    """Mark it `sending`, the last thing before the form filler is told to go. Refused
    unless it is approved as it stands, the switch is on and the day has room."""
    refuse_if_stopped()
    refuse_if_sent(app["id"])
    if app["state"] != APPROVED or app.get("approved") != digest(app):
        raise Refused("This application hasn't been approved as it stands.")
    if (n := sent_today()) >= per_day:
        raise Refused(f"{n} application{'s were' if n != 1 else ' was'} sent today, which is your limit of {per_day}.")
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
    app["sent_at"] = at
    return save(app, SENDING)
