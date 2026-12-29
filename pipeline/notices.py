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

from pipeline import applications, apply_form
from pipeline.applications import APPLIED, APPROVED, BY_HAND, OPEN, READY, SENDING, UNCONFIRMED

WEBHOOK_ENV = "PACKETS_DISCORD_WEBHOOK"
BOARD_URL_ENV = "PACKETS_BOARD_URL"

WAITING = "waiting"
FILLED_IN = "An application is filled in. Look it over, and approve it if it is right."
NOT_SENT = "An application you approved wasn't sent. Open it to see why."
AFTER_A_YES = {
    READY: NOT_SENT,
    OPEN: NOT_SENT,
    BY_HAND: "An application you approved couldn't be sent, so it is yours to do by hand.",
    UNCONFIRMED: "An application you approved may have been sent, but the employer's site didn't confirm it. "
                 "Look for their email. It isn't sent again.",
}


def _log(text: str) -> None:
    print(f"[notices] {text}")


def waits(app: dict, left: int) -> bool:
    """Is it the person's turn? Filled in, or with something only they can answer."""
    return app["state"] == READY or app["state"] == OPEN and app["kit"] and left > 0


def about(app: dict, left: int | None = None) -> tuple[str, str]:
    """(what to remember having said, the sentence), or two blanks when there is nothing
    new. How one they approved ended is said whenever it did, except as it should, which
    the board shows, or by their own hand. One that waits for them is said once, and only
    when `left`, how many things it still needs from them, is given."""
    said, why, history = applications.told(app["id"]), app.get("why") or "", app.get("history") or []
    after_a_yes = len(history) > 1 and history[-2]["state"] in (APPROVED, SENDING)
    if after_a_yes and why and app["state"] != APPLIED and why not in (apply_form.TOOK_BACK, applications.HELD_BACK):
        what, text = f"{app['state']} {history[-1]['at']}", AFTER_A_YES.get(app["state"], "")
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
    if sent:
        applications.keep_told(app_id, what)
    return sent


def after_sending(app_id: str) -> None:
    """Say how one the board was sending ended, when it isn't as it should. Best effort:
    what happened is on record, and the daily run says what this couldn't."""
    if not (os.environ.get(WEBHOOK_ENV) or "").strip():
        return
    try:
        app = applications.load(app_id)
        what, text = about(app)
        if text:
            tell(app_id, what, text, app["ref"])
    except Exception as exc:                     # noqa: BLE001 - its text could name the employer
        _log(f"nothing sent ({type(exc).__name__})")
