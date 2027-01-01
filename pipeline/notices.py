"""The private Discord messages about the person's applications.

**None names a company, a role or a score**: each is a sentence and a link to the
person's board, behind whatever sign-in it has. An application is a random `ref` in its
link, which says nothing to anyone who can't open the board.

`about` works out from an application's record what there is to say, and the record's
folder keeps what was last said (`applications.told`), only once Discord has taken it. So
the board, which sends an approved one, and the daily run (pipeline/packets.py), which
fills them in, can both ask: nothing is said twice, and what one of them couldn't say is
said by the next run."""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from pipeline import applications, apply_form, form_runner
from pipeline.applications import APPLIED, APPROVED, BY_AUTO, BY_HAND, CODE, OPEN, READY, SENDING, UNCONFIRMED

WEBHOOK_ENV = "PACKETS_DISCORD_WEBHOOK"
BOARD_URL_ENV = "PACKETS_BOARD_URL"

WAITING = "waiting"
GOES = "goes "                   # that one goes by itself (pipeline/auto_apply.py): a line before what was last said of it
RECENT = 2 * 86400               # seconds after which it is no news that one went by itself
FILLED_IN = "An application is filled in. Look it over, and approve it if it is right."
WENT = "An application went by itself, and the employer confirmed it. Don't apply to it again elsewhere."
READ_IT = "Open it to read what was sent."
NOT_SENT = "An application wasn't sent after all. Open it to see why."
CODE_WANTED = ("The employer's site has emailed you a code, and one of your applications waits for it. "
               "Enter it on your board within {minutes} minutes.")
NO_CODE = ("An application wasn't sent, because the code from your email wasn't entered. "
           "Open it to try again, or apply by hand.")
CLOSED = "An application couldn't be sent: the posting has closed."
AFTER_A_YES = {
    READY: NOT_SENT,
    OPEN: NOT_SENT,
    BY_HAND: "An application couldn't be sent, so it is yours to do by hand.",
    UNCONFIRMED: "An application may have been sent, but the employer's site didn't confirm it. "
                 "Look for their email. It isn't sent again.",
}


def _log(text: str) -> None:
    print(f"[notices] {text}")


def waits(app: dict, left: int) -> bool:
    """Is it the person's turn? Filled in, or with something only they can answer."""
    return app["state"] == READY or app["state"] == OPEN and app["kit"] and left > 0


def ended(app: dict) -> dict:
    """How the last yes ended: the entry after it in the record's history (`state`, `at`
    and `why`), whatever the daily run has done to the form since. {} when it went as it
    should, hasn't ended, was taken back by the person's own hand, or is tried again: by
    them, or by Auto when what kept it says nothing of the application."""
    history = app.get("history") or []
    yes = max((i for i, was in enumerate(history) if was["state"] in (APPROVED, SENDING, CODE)), default=len(history))
    was = history[yes + 1] if yes + 1 < len(history) else {}
    if was and history[yes]["state"] in (SENDING, CODE) and not app.get("sent_at"):
        return {}                                # `applications.let_go`
    why = was.get("why")                         # one that was sent has none
    own = why in apply_form.THEIR_HAND or bool(why) and app.get("by") == BY_AUTO and apply_form.no_fault(why)
    return was if why and not own else {}


def last_said(app: dict) -> str:
    """What was last said of it, but for the message that it goes by itself, which leaves
    everything else still to be said."""
    said = applications.told(app["id"])
    return said.partition("\n")[2] if said.startswith(GOES) else said


def about(app: dict, left: int | None = None) -> tuple[str, str]:
    """(what to remember having said, the sentence), or two blanks when there is nothing
    new. How a yes ended is said whenever it did, except as it should, which the board
    shows, unless Auto gave it: they weren't there. One that waits for them is said once,
    and only when `left`, how many things it still needs from them, is given."""
    said = last_said(app)
    if was := ended(app):
        what = f"{was['state']} {was['at']}"
        text = CLOSED if app.get("why") == form_runner.WHY["closed"] else NO_CODE if applications.wanted_a_code(app) else (
            AFTER_A_YES.get(BY_HAND if app["state"] == BY_HAND else was["state"], ""))
    elif app["state"] == APPLIED and app.get("by") == BY_AUTO and applications.age(app) < RECENT:
        what, text = f"{APPLIED} {app['sent_at']}", WENT + (f" {applications.UNREAD} {READ_IT}" if applications.unread(app) else "")
    elif left is not None and not said and waits(app, left):
        what = WAITING
        text = FILLED_IN if app["state"] == READY else (
            f"An application needs {'an answer' if left == 1 else f'{left} answers'} from you.")
    else:
        return "", ""
    return (what, text) if text and what != said else ("", "")


def link(query: str) -> str:
    board = (os.environ.get(BOARD_URL_ENV) or "").strip().rstrip("/")
    return f"{board}/{query}" if board else ""


def set_up() -> bool:
    """Has the person given somewhere to send them to?"""
    return bool((os.environ.get(WEBHOOK_ENV) or "").strip())


def send(text: str, *, urlopen=None) -> bool:
    """Whether Discord took it."""
    import urllib.request

    from pipeline import daily_digest
    webhook = (os.environ.get(WEBHOOK_ENV) or "").strip()
    if not webhook.lower().startswith("https://"):
        _log(f"nothing sent: {WEBHOOK_ENV} is " + ("not an https:// link" if webhook else "not set"))
        return False
    return daily_digest._post(webhook, {"content": text, "allowed_mentions": {"parse": []}}, None,
                              urlopen or urllib.request.urlopen)


def tell(app_id: str, what: str, text: str, ref: str, *, urlopen=None) -> bool:
    """Send one application's message, and remember it once it has gone."""
    sent = send("\n".join(filter(None, (text, link(f"?application={ref}")))), urlopen=urlopen)
    return sent and applications.keep_told(app_id, what)


def moved_on(rows: list[dict], app: dict) -> bool:
    """Has the person skipped its role meanwhile, or marked it Applied? Not when it was
    sent, which marks it."""
    if app["state"] == APPLIED:
        return False
    try:
        return apply_form._on_board(rows, app).get("status_canonical") != "Evaluated"
    except applications.Refused:                 # no such row now, which may be why it wasn't sent
        return False


def code_wanted(app: dict) -> None:
    """Say that a form is open for them until they enter the code from their email. Best
    effort: the board says it too."""
    if not set_up():
        return
    try:
        left = datetime.fromisoformat(app["code"]["until"]) - datetime.now().astimezone()
        tell(app["id"], f"{CODE} {app['code']['until']}", CODE_WANTED.format(minutes=max(1, int(left.total_seconds() // 60))), app["ref"])
    except Exception as exc:                     # noqa: BLE001 - its text could name the employer
        _log(f"nothing sent ({type(exc).__name__})")


def after_sending(career_ops, app_id: str) -> None:
    """Say how one the board was sending ended, when it isn't as it should or Auto sent it.
    Best effort: what happened is on record, and the daily run says what this couldn't."""
    if not set_up():
        return
    try:
        app = applications.load(app_id)
        what, text = about(app)
        if text and (app["state"] == UNCONFIRMED or not moved_on(apply_form._rows(Path(career_ops)), app)):
            tell(app_id, what, text, app["ref"])
    except Exception as exc:                     # noqa: BLE001 - its text could name the employer
        _log(f"nothing sent ({type(exc).__name__})")
