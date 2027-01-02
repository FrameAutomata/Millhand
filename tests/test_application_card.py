"""One application on the board: what its card says (pipeline/application_card.py), and
the routes the page drives it with. The rules themselves are tests/test_apply_form.py's,
whose desk and stand-in for the form filler are used here; the page in a real browser is
tests/test_application_page.py's."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from pipeline import application_card, applications, apply_form, employer_posting, form_answers, form_runner, notices  # noqa: E402
from pipeline.applications import APPLIED, APPROVED, BY_HAND, OPEN, READY, SENDING, UNCONFIRMED, Refused  # noqa: E402
from pipeline.app import features  # noqa: E402
from tests.test_app_server import LAN_PASSWORD, LAN_PEER, OWNER_LOGIN, _basic  # noqa: E402
from tests.test_apply_form import FORM, GENDER, NAME, RESUME, SETTINGS, WHY, desk, q  # noqa: E402, F401

ROW = {"num": "1", "company": "Globex", "role": "Data Engineer", "url": FORM}
POSTS = {"start": {}, "answer": {"id": "x", "question": "x", "answer": "x"}, "agree": {"text": "x"}, "self-id": {"answers": {}},
         "fill": {}, "send": {"shown": "x"}, "code": {"code": "x"}, "withdraw": {}, "stop": {"stopped": True}}


@pytest.fixture
def board(desk, monkeypatch):  # noqa: F811
    """The board over that desk. `post` sends one of the card's requests, `ended` waits for
    the task it started, and `hold` keeps the form filler at its last step."""
    from pipeline.app import server
    monkeypatch.setattr(server, "_tasks", type(server._tasks)())
    monkeypatch.setattr(server, "_work_running", None)
    monkeypatch.setattr(features, "application_gaps", lambda *a, **k: [])
    monkeypatch.setattr(features, "kit_gaps", lambda *a, **k: [])
    client = TestClient(server.app, base_url="http://localhost")

    def post(what, c=None, **body):
        return (c or client).post(f"/api/application/{what}", json={**(ROW if what != "stop" else {}), **body})

    def ended(r):
        assert r.status_code == 200, r.text
        for _ in range(1000):
            task = client.get(f"/api/tasks/{r.json()['task_id']}").json()
            if task["status"] != "pending":
                return task
            time.sleep(0.01)
        raise AssertionError("it never finished")

    def card(num="1", **row):
        r = client.get(f"/api/application/{num}", params={k: v for k, v in {**ROW, **row}.items() if k != "num"})
        assert r.status_code == 200, r.text
        return r.json()

    def ready(*questions, ends_in="done", **how):
        desk.filler(*questions, **how)
        assert ended(post("start"))["status"] == ends_in
        return card()

    def hold():
        """The next send stops just before it is told to go, until `go` is set."""
        there, go, run = threading.Event(), threading.Event(), desk.filler

        def held(app, mode, *, ready=None, code=None, **job):
            if mode != "send":
                return run(app, mode, ready=ready, **job)

            def slow(event):
                there.set()
                assert go.wait(10)
                ready(event)
            return run(app, mode, ready=slow, code=code, **job)
        monkeypatch.setattr(apply_form, "_run", held)
        return there, go
    return SimpleNamespace(**{**vars(desk), "desk": desk, "filler": lambda: desk.filler, "server": server, "client": client, "post": post,
                              "ended": ended, "card": card, "ready": ready, "hold": hold})


@pytest.fixture
def waiting(board, monkeypatch):
    """One whose employer's site has just emailed them a code. (its card, the send's
    answer, the messages that went to Discord, the wait for the card to say something else)."""
    told = []
    monkeypatch.setenv(notices.WEBHOOK_ENV, "https://discord.example/x")
    monkeypatch.setenv(notices.BOARD_URL_ENV, "https://board.example")
    monkeypatch.setattr(notices, "send", lambda text, **_: told.append(text) or True)

    def until(state, wrong=False):
        for _ in range(1000):
            # The record says `code` a moment before the board can take one.
            if (card := board.card())["state"] == state and (
                    state != "code" or apply_form._codes and card["code"]["wrong"] == wrong):
                return card
            time.sleep(0.01)
        raise AssertionError(f"it is still {card['state']}")

    def ask(codes=1):
        sent = board.post("send", shown=board.ready(codes=codes)["shown"])
        return until("code"), sent
    return SimpleNamespace(ask=ask, until=until, told=told)


def test_the_code_from_their_email(board, waiting, capsys):
    card, sent = waiting.ask(codes=2)
    assert {k: card["code"][k] for k in ("to", "length", "wrong")} == {"to": "p***@example.com", "length": 8, "wrong": False}
    assert card["task"]["doing"] == "send" and board.server._tasks.get(card["task"]["id"])["steps"] == ["Waiting for the code from your email"]
    [row] = [r for r in board.client.get("/api/jobs").json()["rows"] if r["num"] == "1"]
    assert row["application"] == "code"
    r = board.post("code", code="AB12")
    assert r.status_code == 409 and "8 letters and digits. This has 4" in r.json()["detail"] and board.card()["state"] == "code"
    assert board.post("code", code=" AB12 cd34").status_code == 200
    waiting.until("code", wrong=True)
    board.post("code", code="AB12-cd35")
    assert board.ended(sent)["status"] == "done" and board.card()["state"] == "applied" and board.row()["status"] == "Applied"
    assert [code for code, _ in board.filler().given] == ["AB12cd34", "AB12cd35"] and board.filler().sent == 1
    [text] = waiting.told                        # once
    assert "emailed you a code" in text and "?application=" in text
    said = text + "".join(capsys.readouterr()) + str(board.server._tasks.get(card["task"]["id"]))
    assert not [word for word in ("Globex", "example.com", "AB12cd3") if word in said]


@pytest.mark.parametrize("how,why", [("by hand", apply_form.RATHER_BY_HAND), ("stop", apply_form.STOPPED_WAITING)])
def test_a_code_they_do_not_enter(board, waiting, how, why):
    _, sent = waiting.ask()
    if how == "by hand":
        assert board.post("code", code="").json()["state"] == "by hand"
    else:
        assert board.post("stop", stopped=True).json() == {"stopped": True, "on_its_way": False}
    assert board.ended(sent)["error"] == why
    card = board.card()
    assert (card["state"], card["why"], card["again"], card["wanted_code"]) == ("by hand", why, True, True)
    assert board.filler().given == []
    assert board.post("code", code="AB12cd34").status_code == 409
    time.sleep(0.05)
    assert len(waiting.told) == 1                # they know: it was their own doing


def test_no_code_in_time_is_said(board, waiting, monkeypatch):
    monkeypatch.setattr(board.server.apply_form, "code_from_board", lambda app: "")
    sent = board.post("send", shown=board.ready(codes=1)["shown"])
    assert board.ended(sent)["status"] == "done"
    card = board.card()
    assert (card["state"], card["why"], card["closed"]) == ("by hand", form_runner.WHY["no_code"], False)
    with monkeypatch.context() as patch:
        patch.setattr(application_card.apply_kit, "_employer", lambda co, job: {"closed": True})
        assert board.card()["closed"]            # so trying again is no use
    for _ in range(200):
        if len(waiting.told) == 2:
            break
        time.sleep(0.01)
    assert waiting.told[-1].startswith(notices.NO_CODE) and notices.CODE_WANTED[:30] in waiting.told[0]


def test_try_again_on_one_that_wanted_a_code(board, waiting):
    _, sent = waiting.ask()
    board.post("code", code="")
    board.ended(sent)
    assert "unless you ask for it" in board.ended(board.post("start"))["error"]          # a page from before this
    assert board.card()["wanted_code"]
    board.board(("Globex", "Data Engineer", ROW["url"], "Applied"))
    card = board.card()
    assert "shows this role as Applied" in card["refused"]                               # by hand meanwhile, say
    board.board(("Globex", "Data Engineer", ROW["url"], "Evaluated"))
    assert board.ended(board.post("start", again=True))["status"] == "done"
    card = board.card()
    assert (card["state"], card["sent_at"], card["wanted_code"], card["last"]) == ("open", "", False, "")
    [ask] = card["asks"]
    assert board.post("agree", text=ask["text"]).status_code == 200
    board.ended(board.post("fill"))
    assert applications.told(applications.names()[0]) and len(waiting.told) == 1
    assert notices.about(applications.everything()[0], 0) == ("", "")                    # they are at it
    sent = board.post("send", shown=board.card()["shown"])
    waiting.until("code")
    board.post("code", code="AB12cd34")
    assert board.ended(sent)["status"] == "done" and board.card()["state"] == "applied" and board.filler().sent == 2


def test_a_board_that_restarted_while_it_waited_for_the_code(board):
    board.ready()
    [app] = applications.everything()
    applications.approve(app, applications.digest(app))
    applications.begin(app, 5)
    app["code"] = {"to": "", "length": 8, "wrong": False, "until": "2026-12-01T10:00:00+00:00"}
    applications.save(app, applications.CODE)
    [row] = [r for r in board.client.get("/api/jobs").json()["rows"] if r["num"] == "1"]
    assert row["application"] == "by hand"
    card = board.card()
    assert (card["state"], card["why"]) == ("by hand", applications.CUT_OFF_WAITING) and card["listed"]


def _answers(card):
    return {i["label"]: i for i in card["items"]}


# ── the whole of it ──────────────────────────────────────────────────────────

def test_from_nothing_to_sent(board, capsys):
    assert board.card()["state"] == "" and board.card()["refused"] == ""
    card = board.ready(NAME, RESUME, WHY)
    assert card["state"] == OPEN and card["waiting"] and _answers(card)["Why Globex?"]["state"] == "needed"
    card = board.post("answer", id="question_1", question="Why Globex?", answer="It moves data.").json()
    assert card["state"] == OPEN and not card["waiting"]
    assert board.ended(board.post("fill"))["result"] == {"state": READY}
    card = board.card()
    assert {i["label"]: i["shown"] for i in card["items"]} == {
        "First Name": "Pat", "Resume/CV": "Pat Doe - Resume.pdf", "Why Globex?": "It moves data."}
    assert board.filler().sent == 0
    task = board.ended(board.post("send", shown=card["shown"]))
    assert task["result"] == {"state": APPLIED} and board.filler().sent == 1
    card = board.card()
    assert (card["state"], card["status"], card["again"]) == (APPLIED, "Applied", False) and card["pictures"].keys() == {"filled", "sent"}
    # Nobody reading the server's log learns who, what or which answer.
    out = "".join(capsys.readouterr())
    assert not [word for word in ("Globex", "Data Engineer", "globex", "Pat", "moves data") if word in out]


def test_a_form_with_nothing_to_ask_is_filled_in_at_once(board):
    card = board.ready()
    assert card["state"] == READY and card["shown"] == applications.digest(applications.load("greenhouse-77"))
    assert board.filler().modes() == ["read", "prepare"]


# ── what is shown is what is sent ────────────────────────────────────────────

def test_an_answer_changed_elsewhere_is_said_and_the_old_one_shown(board):
    board.ready(NAME, WHY)
    board.post("answer", id="question_1", question="Why Globex?", answer="As shown.")
    board.ended(board.post("fill"))
    item = _answers(board.card())["Why Globex?"]
    form_answers.save(apply_form.job_for_row(board.row()), {**item, "options": []}, "Something newer.")
    now = _answers(board.card())["Why Globex?"]
    assert (now["shown"], now["changed"], item["changed"]) == ("As shown.", True, False)
    board.ended(board.post("send", shown=board.card()["shown"]))
    assert board.filler().runs[-1][1]["answers"]["question_1"] == {"text": "As shown."}


def test_a_yes_to_something_else_sends_nothing(board):
    card = board.ready(NAME, q("question_1", "Notes", required=False))
    old = card["shown"]
    board.post("answer", id="question_1", question="Notes", answer="A thought.")
    for state in (OPEN, READY):
        assert board.card()["state"] == state
        r = board.post("send", shown=old)
        assert r.status_code == 409 and "changed since you looked" in r.json()["detail"]
        if state == OPEN:
            board.ended(board.post("fill"))
    assert board.filler().sent == 0 and board.card()["task"] is None


def test_an_answer_to_a_question_the_form_no_longer_asks(board):
    board.ready(NAME, WHY)
    for change in ({"id": "question_9"}, {"question": "Do you agree?"}):
        r = board.post("answer", **{"id": "question_1", "question": "Why Globex?", "answer": "x", **change})
        assert r.status_code == 409 and "changed since" in r.json()["detail"]


def test_a_line_to_agree_to_is_shown_whole_and_only_once_agreed(board):
    line = "By applying you agree to the Globex terms."
    card = board.ready(words=["Apply", "Data Engineer", line])
    assert card["asks"] == [{"text": line, "why": "agree", "agreed": False, "usual": False}] and card["waiting"]
    assert board.post("agree", text="By applying you agree to nothing.").status_code == 409
    card = board.post("agree", text=line).json()
    assert card["asks"][0]["agreed"] and not card["waiting"]


def test_a_long_notice_is_shown_whatever_else_it_mentions(board):
    """Only its first part is judged, so what it has them agree to may be further on."""
    notice = "We use AI-assisted screening of your application " + "and we keep our records tidy " * 40 + (
        "and by submitting this form you agree to binding arbitration")
    card = board.ready(words=[f"Apply\nData Engineer\n{notice}"])
    assert [a["text"] for a in card["asks"]] == [notice] and card["state"] == OPEN


# ── sending ──────────────────────────────────────────────────────────────────

def test_a_second_tap_watches_the_first(board):
    shown = board.ready()["shown"]
    there, go = board.hold()
    first = board.post("send", shown=shown)
    assert there.wait(10)
    second = board.post("send", shown=shown)
    assert second.json() == first.json() and board.card()["task"] == {"id": first.json()["task_id"], "doing": "send"}
    for what in ("start", "fill", "answer", "self-id"):
        r = board.post(what, **POSTS[what])
        assert r.status_code == 409 and "on its way out" in r.json()["detail"], what
    go.set()
    assert board.ended(first)["result"] == {"state": APPLIED} and board.filler().sent == 1


def test_taken_back_while_it_is_in_the_browser(board):
    shown = board.ready()["shown"]
    there, go = board.hold()
    sending = board.post("send", shown=shown)
    assert there.wait(10)
    card = board.post("withdraw").json()
    assert (card["state"], card["why"]) == (READY, apply_form.TOOK_BACK)
    go.set()
    assert board.ended(sending)["status"] == "error" and board.filler().sent == 0
    assert board.card()["state"] == READY and applications.sent_at("greenhouse-77") == ""


@pytest.mark.parametrize("how,says", [("withdraw", "took it back"), ("stop", "stopped")])
def test_one_waiting_its_turn_can_still_be_kept_back(board, how, says):
    shown = board.ready()["shown"]
    with applications.one_at_a_time():           # another is being sent
        sending = board.post("send", shown=shown)
        assert board.card()["state"] == APPROVED
        board.post(how, **POSTS[how])
        assert says in board.ended(sending)["error"]
    card = board.card()
    assert card["state"] == READY and says in card["why"] and card["stopped"] == (how == "stop")
    board.post("stop", stopped=False)
    assert board.filler().sent == 0 and board.card()["state"] == READY     # switched back on, it still wants a yes


def test_stopped_and_switched_back_on_still_wants_a_new_yes(board):
    """However quickly: the form filler never saw the switch."""
    shown = board.ready()["shown"]
    there, go = board.hold()
    sending = board.post("send", shown=shown)
    assert there.wait(10)
    for stopped in (True, False):
        assert board.post("stop", stopped=stopped).json() == {"stopped": stopped, "on_its_way": False}
    go.set()
    assert board.ended(sending)["error"] == applications.HELD_BACK and board.filler().sent == 0
    card = board.card()
    assert (card["state"], card["why"], card["stopped"]) == (READY, applications.HELD_BACK, False)
    assert board.ended(board.post("send", shown=card["shown"]))["result"] == {"state": APPLIED}


def test_they_stay_stopped_when_autos_settings_cannot_be_read(board):
    """Those say which employers are never applied to, and which switch-on this is."""
    applications._write(applications.DIR / applications.AUTO, {"on": "yes"})
    assert board.post("stop", stopped=True).json()["stopped"]
    refused = board.post("stop", stopped=False)
    assert refused.status_code == 409 and "Auto's settings" in refused.json()["detail"] and applications.stopped()
    applications._write(applications.DIR / applications.AUTO, {"on": True, "since": "before"})
    assert not board.post("stop", stopped=False).json()["stopped"] and applications.auto()["since"] not in ("", "before")


def test_a_form_waiting_to_be_filled_in_is_dropped_as_soon_as_stop_is_pressed(board):
    board.ready()
    with applications.one_at_a_time():
        filling = board.post("fill")
        board.post("stop", stopped=True)
        assert board.ended(filling)["error"] == applications.STOPPED


def test_stop_says_when_one_has_already_gone(board, monkeypatch):
    shown = board.ready()["shown"]
    begin, said = applications.begin, []

    def gone(*a):
        app = begin(*a)
        said.append(board.post("stop", stopped=True).json())
        return app
    monkeypatch.setattr(applications, "begin", gone)
    assert board.ended(board.post("send", shown=shown))["result"] == {"state": APPLIED}
    assert said == [{"stopped": True, "on_its_way": True}]


def test_stop_sees_one_that_has_gone_and_is_not_on_record_yet(board, monkeypatch):
    """A terminal, between making SENT and saving that it is sending."""
    app = applications.load(board.ready() and "greenhouse-77")
    applications.approve(app, applications.digest(app))
    (applications.folder("greenhouse-77") / applications.SENT).write_text("2026-12-29T10:00:00")
    assert applications.stop() is False          # nobody is sending it: it was cut off
    app = applications.load("greenhouse-77")
    for minutes, gone in ((1, True), (60, False)):       # a form filler that is a service may still be at it
        at = (applications._now() - timedelta(minutes=minutes)).isoformat()
        applications._write(applications.folder("greenhouse-77") / applications.RECORD,
                            {**app, "state": SENDING, "history": [*app["history"], {"at": at, "state": SENDING}]})
        assert applications.stop() is gone
    applications._write(applications.folder("greenhouse-77") / applications.RECORD, app)
    monkeypatch.setattr(applications, "held_elsewhere", lambda: True)
    assert applications.stop() is True and applications.load("greenhouse-77")["state"] == APPROVED


def test_the_card_says_when_a_terminal_may_be_sending_it(board, monkeypatch):
    app = applications.load(board.ready() and "greenhouse-77")
    applications.approve(app, applications.digest(app))
    assert board.card()["held"] is False
    monkeypatch.setattr(applications, "held_elsewhere", lambda: True)
    assert board.card()["held"] is True


def test_a_second_yes_from_another_window_does_not_undo_the_first(board):
    """Approved at a terminal, and again on the card while the terminal is sending it."""
    app = applications.load(board.ready() and "greenhouse-77")
    app = applications.approve(app, shown := applications.digest(app))
    there, go = board.hold()
    out = []
    terminal = threading.Thread(target=lambda: out.append(apply_form.send(board.co, "greenhouse-77")["state"]))
    terminal.start()
    assert there.wait(10)
    second = board.post("send", shown=shown)
    go.set()
    terminal.join(10)
    assert out == [APPLIED] and board.filler().sent == 1 and "isn't sent again" in board.ended(second)["error"]


def test_something_they_said_yes_to_that_no_longer_applies(board, monkeypatch):
    """It is looked at once more, and then it goes: not refused again and again."""
    line, words = "By applying you agree to the Globex terms.", ["Apply", "Data Engineer"]
    board.ready(words=[*words, line])
    board.post("agree", text=line)
    board.ended(board.post("fill"))
    monkeypatch.setattr(apply_form, "statements", lambda *a: [])
    assert "What you said yes to has changed" in board.ended(board.post("send", shown=board.card()["shown"]))["error"]
    card = board.card()
    assert card["state"] == READY and card["asks"] == [] and board.filler().sent == 0
    assert board.ended(board.post("send", shown=card["shown"]))["result"] == {"state": APPLIED}


def test_one_made_before_there_was_a_card(board):
    board.ready()
    at = applications.folder("greenhouse-77") / applications.RECORD
    at.write_text(json.dumps({k: v for k, v in json.loads(at.read_text()).items() if k not in ("ref", "rev", "kit")}))
    card = board.card()
    assert card["state"] == READY and card["kit"] and board.client.get(card["pictures"]["filled"]).status_code == 200
    assert board.ended(board.post("send", shown=card["shown"]))["result"] == {"state": APPLIED}


def test_what_was_sent_is_never_said_to_need_filling_in_again(board):
    board.ready(NAME, WHY)
    board.post("answer", id="question_1", question="Why Globex?", answer="As sent.")
    board.ended(board.post("fill"))
    board.ended(board.post("send", shown=board.card()["shown"]))
    item = _answers(board.card())["Why Globex?"]
    form_answers.save(apply_form.job_for_row(board.row()), {**item, "options": []}, "Something newer.")
    now = _answers(board.card())["Why Globex?"]
    assert (now["shown"], now["changed"]) == ("As sent.", False)


def test_an_answer_clears_what_was_said_of_it_before(board):
    board.ready(NAME, WHY)
    applications.save(applications.load("greenhouse-77"), OPEN, "It wasn't sent: something needs an answer.")
    assert board.post("answer", id="question_1", question="Why Globex?", answer="It moves data.").json()["why"] == ""


def test_the_switch(board):
    board.ready()
    assert board.post("stop", stopped=True).json() == {"stopped": True, "on_its_way": False}
    assert board.client.get("/api/capabilities").json()["applications_stopped"] is True
    assert "stopped" in board.ended(board.post("send", shown=board.card()["shown"]))["error"]
    assert "stopped" in board.ended(board.post("start"))["error"]
    assert board.post("stop", stopped=False).json() == {"stopped": False, "on_its_way": False} and board.filler().sent == 0


def test_an_approval_outlives_a_restart(board):
    shown = board.ready()["shown"]
    applications.approve(applications.load("greenhouse-77"), shown)
    card = board.card()
    assert card["state"] == APPROVED and card["task"] is None and card["shown"] == shown
    assert board.ended(board.post("send", shown=shown))["result"] == {"state": APPLIED}


def test_one_nobody_is_sending_any_more_is_told_as_it_is(board):
    board.ready()
    app = applications.load("greenhouse-77")
    applications.approve(app, applications.digest(app))
    applications.begin(app, 5)
    with applications.one_at_a_time():           # somebody holds it: it may still be going
        pass
    applications.save({**applications.load("greenhouse-77"), "state": SENDING})
    assert board.card()["state"] == UNCONFIRMED and board.client.get("/api/jobs").json()["rows"][0]["application"] == UNCONFIRMED


def test_what_went_wrong_is_named_by_its_kind_alone(board, monkeypatch, capsys):
    board.ready()

    def broken(*a, **k):
        raise RuntimeError("/home/pat/Globex")
    monkeypatch.setattr(apply_form, "_send", broken)
    task = board.ended(board.post("send", shown=board.card()["shown"]))
    assert task["error"] == board.server._APPLICATION_CRASHED and capsys.readouterr().out.count("RuntimeError") == 1
    assert board.card()["state"] == READY


# ── what the card says ───────────────────────────────────────────────────────

def test_a_never_apply_employer_is_refused_before_anything_is_read(board):
    board.settings.write_text(SETTINGS.replace("[Initech]", "[Globex]"), encoding="utf-8")
    board.desk.filler()
    assert "never-apply" in board.card()["refused"] and "never-apply" in board.ended(board.post("start"))["error"]
    assert board.filler().runs == []


def test_also_when_the_other_link_is_on_the_employers_own_site(board):
    board.ready()
    other = "https://careers.globex.example/jobs?gh_jid=77"
    board.board(("Globex", "Data Engineer", FORM, "Evaluated"), ("Globex", "Data Engineer, Platform", other, "Evaluated"))
    assert board.card(num="2", company="Globex", role="Data Engineer, Platform", url=other)["elsewhere"] == "1"


def test_one_job_found_twice_has_one_card(board):
    other = "https://job-boards.greenhouse.io/globex/jobs/77?gh_src=indeed"
    board.ready()
    board.board(("Globex", "Data Engineer", FORM, "Evaluated"), ("Globex Inc", "Data Engineer II", other, "Evaluated"))
    second = {"num": "2", "company": "Globex Inc", "role": "Data Engineer II", "url": other}
    card = board.card(**second)
    assert card["state"] == "" and card["elsewhere"] == "1"
    assert "is the same job as role 1" in board.ended(board.post("start", **second))["error"]
    r = board.post("answer", **{**second, "id": "first_name", "question": "First Name", "answer": "x"})
    assert r.status_code == 409 and board.card()["state"] == READY
    # Once it was sent, both say so.
    board.ended(board.post("send", shown=board.card()["shown"]))
    assert board.card(**second)["state"] == APPLIED


def test_only_self_identification_stands_in_the_way(board):
    card = board.ready(NAME, {**GENDER, "required": True})
    assert card["state"] == BY_HAND and card["only_self_id"] and card["again"]
    assert board.post("self-id", answers={"gender": "Purple"}).status_code == 409
    card = board.post("self-id", answers={"gender": "Male"}).json()
    assert card["state"] == OPEN and _answers(card)["Gender"]["answer"] == "Male"
    board.ended(board.post("fill"))
    assert _answers(board.card())["Gender"]["shown"] == "Male"
    card = board.post("self-id", answers={"gender": ""}).json()     # and taken back
    assert _answers(card)["Gender"]["answer"] == ""


def test_one_that_was_cut_short_says_to_carry_on(board, monkeypatch):
    monkeypatch.setattr(apply_form.apply_kit, "build", lambda *a, **k: {"built": False, "notes": ["No profile."]})
    card = board.ready(ends_in="error")
    assert card["state"] == OPEN and not card["kit"]
    assert "cut short" in board.ended(board.post("fill"))["error"]


def test_a_record_that_cannot_be_read_leaves_the_board_up(board):
    board.ready()
    (applications.folder("greenhouse-77") / applications.RECORD).write_text("{", encoding="utf-8")
    assert board.client.get("/api/jobs").json()["rows"][0]["application"] == ""
    r = board.client.get("/api/application/1", params=ROW)
    assert r.status_code == 409 and "output/applications/greenhouse-77" in r.json()["detail"] and str(board.tmp) not in r.text


def test_a_send_that_goes_wrong_is_said_by_a_message_once_its_task_has_ended(board, monkeypatch):
    """The page may be closed. One that went as it should says nothing."""
    said = []
    monkeypatch.setenv(notices.WEBHOOK_ENV, "https://discord.example/x")

    def send(text, **_):
        said.append((text.split("\n")[0], sum(t["status"] == "pending" for t in board.server._tasks._tasks.values())))
        return True
    monkeypatch.setattr(notices, "send", send)
    card = board.ready()
    board.filler().form["seen"] = "v2"
    assert board.ended(board.post("send", shown=card["shown"]))["result"] == {"state": OPEN}
    for _ in range(200):
        if said:
            break
        time.sleep(0.01)
    assert said == [(notices.NOT_SENT, 0)]
    board.ended(board.post("fill"))
    assert board.ended(board.post("send", shown=board.card()["shown"]))["result"] == {"state": APPLIED}
    time.sleep(0.1)
    assert len(said) == 1


def test_a_link_finds_the_role_whatever_its_status(board):
    board.ready()
    ref = applications.load("greenhouse-77")["ref"]
    for status in ("Evaluated", "SKIP"):
        board.board(("Globex", "Data Engineer", FORM, status), ("Acme", "Analyst", "https://careers.example/2", "Evaluated"))
        assert [r["application_ref"] for r in board.client.get("/api/jobs").json()["rows"]] == [ref, ""]


def test_another_record_that_cannot_be_read_stops_sending_but_shows_this_one(board):
    card = board.ready()
    other = applications.folder("greenhouse-11")
    other.mkdir()
    (other / applications.RECORD).write_text("{", encoding="utf-8")
    now = board.card()
    assert now["state"] == READY and "greenhouse-11" in now["refused"] and _answers(now) == _answers(card)
    assert board.client.get(card["pictures"]["filled"]).status_code == 200
    assert "greenhouse-11" in board.ended(board.post("send", shown=card["shown"]))["error"] and board.filler().sent == 0


@pytest.mark.parametrize("state,why,tag", [
    (OPEN, "", "open"), (READY, "", "ready"), (READY, "It was stopped.", "not sent"), (APPROVED, "", "not sent"),
    (UNCONFIRMED, "", "unconfirmed"), (APPLIED, "", ""), (BY_HAND, "It asks for a login.", "by hand"),
    (BY_HAND, form_runner.WHY["closed"], "")])
def test_the_list_says_what_is_waiting(board, state, why, tag):
    board.ready()
    applications.save(applications.load("greenhouse-77"), state, why)
    rows = [*board.server.state_sync.board_rows(board.tracker)]
    application_card.flag(board.co, rows)
    assert [r["application"] for r in rows] == [tag] and board.card()["listed"] is bool(tag)
    application_card.flag(board.co, rows := [{**rows[0], "status_canonical": "SKIP"}])
    assert rows[0]["application"] == ""


@pytest.mark.parametrize("touched, state, tag", [
    ({}, OPEN, ""), ({}, READY, ""), ({}, BY_HAND, ""), ({}, APPROVED, "not sent"), ({}, UNCONFIRMED, "unconfirmed"),
    ({"theirs": True}, READY, "ready"), ({"theirs": None}, READY, "ready"), ({"yours": True}, READY, "ready"), ({"touched": True}, OPEN, "open"),
    ({"given": {"q": {"label": "Q", "answer": "A"}}}, OPEN, "open"), ({"history": [{"state": APPROVED}]}, READY, "ready"),
    ({"history": [{"state": APPROVED, "by": "auto"}]}, READY, ""), ({"tries": ["2026-12-01"]}, READY, "ready"),
    ({"agreed": ["Our terms."], "asks": [{"text": "Our terms.", "why": "agree"}]}, OPEN, "open"),
    ({"agreed": ["Our notice."], "asks": [{"text": "Our notice.", "why": "agree", "usual": True}]}, OPEN, "")])
def test_one_in_another_country_leaves_the_list_unless_they_had_a_hand_in_it(board, monkeypatch, touched, state, tag):
    """Where the job is may only be known once its form is filled in. The row still opens it."""
    board.ready()
    app = {**applications.load("greenhouse-77"), "theirs": False, **touched}
    if app["theirs"] is None:                    # a record from before that was kept
        del app["theirs"]
    applications.save(app, state, "It asks for a login." if state == BY_HAND else "")
    board.settings.write_text("searches:\n  - {name: r, is_remote: true, country_indeed: USA}\n" + SETTINGS, encoding="utf-8")
    employer_posting._save(board.co, apply_form.job_for_row(board.row()), employer_posting.Posting(
        employer_posting.CONFIRMED, url=FORM, place="Remote, Canada", checked="2026-12-01T00:00:00+00:00"))
    application_card.flag(board.co, rows := board.server.state_sync.board_rows(board.tracker))
    card = board.card()
    assert (rows[0]["area"], rows[0]["application"], card["area"], card["state"]) == ("Canada", tag, "Canada", state)
    assert card["listed"] is bool(tag) and rows[0]["application_ref"] == app["ref"]


@pytest.mark.parametrize("what", ["answer", "agree", "self-id", "fill"])
def test_whatever_they_say_on_the_card_is_a_hand_in_it(board, what):
    line = "By applying you agree to our terms of use."
    board.ready(NAME, *([] if what == "fill" else [WHY, GENDER]), words=["Apply", "Data Engineer", *([] if what == "fill" else [line])])
    applications.save({**applications.load("greenhouse-77"), "theirs": False})
    assert applications.out_of_reach(applications.load("greenhouse-77"), {"area": "Canada"})
    said = {"answer": {"id": "question_1", "question": "Why Globex?", "answer": "It moves data."}, "agree": {"text": line}, "self-id": {"answers": {"gender": "Male"}}}
    said = board.post(what, **said.get(what, {}))
    assert said.status_code == 200 and (what != "fill" or board.ended(said)["status"] == "done")
    assert not applications.out_of_reach(applications.load("greenhouse-77"), {"area": "Canada"})


def test_one_ruled_out_before_its_kit_was_built_is_not_on_the_list(board):
    """It would be there for every form that asks for a login."""
    board.ready()
    app = applications.load("greenhouse-77")
    applications.save({**app, "kit": False}, BY_HAND, "It asks for a login.")
    application_card.flag(board.co, rows := board.server.state_sync.board_rows(board.tracker))
    assert rows[0]["application"] == "" and board.card()["listed"] is False


def test_one_left_to_them_stays_on_the_list_when_the_form_is_read_again(board):
    board.ready()
    applications.save(applications.load("greenhouse-77"), BY_HAND, "It asks for a login.")
    board.filler().on_read = {"outcome": "not_sent", "why": "login"}
    for _ in range(2):
        board.ended(board.post("start"))
    app = applications.load("greenhouse-77")
    application_card.flag(board.co, rows := board.server.state_sync.board_rows(board.tracker))
    assert app["state"] == BY_HAND and not app["kit"] and rows[0]["application"] == BY_HAND and board.card()["listed"] is True


@pytest.mark.parametrize("status", ["Applied", "Rejected"])
def test_but_not_for_an_application_to_a_job_that_is_only_alike(board, status):
    board.ready()
    applications.save(applications.load("greenhouse-77"), BY_HAND, "It asks for a login.")
    board.board(("Globex", "Data Engineer", FORM, "Evaluated"),
                ("Globex", "Senior Data Engineer", "https://www.linkedin.com/jobs/view/4000000001", status))
    application_card.flag(board.co, rows := board.server.state_sync.board_rows(board.tracker))
    assert rows[0]["application"] == BY_HAND and board.card()["listed"] is True


@pytest.mark.parametrize("why", ["title", "posting", "never"])
def test_one_left_to_them_goes_once_there_is_nothing_to_do(board, why):
    """They applied from the other job board's row, or never apply to that employer."""
    board.ready()
    app = applications.load("greenhouse-77")
    if why == "never":
        app["about"]["company"] = "Initech"
    applications.save(app, BY_HAND, "It asks for a login.")
    other = {"title": ("Globex", "Data Engineer", "https://www.linkedin.com/jobs/view/4000000001", "Applied"),
             "posting": ("Globex", "Platform Lead", "https://careers.globex.example/jobs?gh_jid=77", "Applied"),
             "never": ("Hooli", "Platform Lead", "https://careers.hooli.example/1", "Applied")}[why]
    board.board(("Globex", "Data Engineer", FORM, "Evaluated"), other)
    application_card.flag(board.co, rows := board.server.state_sync.board_rows(board.tracker))
    assert [r["application"] for r in rows] == ["", ""] and board.card()["listed"] is False


def test_a_record_from_before_links_had_names(board):
    """Its stand-in name can't be worked out from the posting's id, which anyone can look up."""
    board.ready()
    at = applications.folder("greenhouse-77") / applications.RECORD
    app = json.loads(at.read_text(encoding="utf-8"))
    del app["ref"]
    at.write_text(json.dumps(app), encoding="utf-8")
    ref = applications.load("greenhouse-77")["ref"]
    assert ref != hashlib.sha256(b"greenhouse-77").hexdigest()[:16] and application_card.by_ref(ref)["id"] == "greenhouse-77"
    assert applications.save(applications.load("greenhouse-77"))["ref"] == applications.load("greenhouse-77")["ref"] == ref


def test_the_card_says_that_the_posting_has_closed(board, monkeypatch):
    board.ready()
    assert board.card()["closed"] is False
    monkeypatch.setattr(application_card.apply_kit, "_employer", lambda co, job: {"closed": True})
    assert board.card()["closed"] is True
    applications.begin(applications.approve(app := applications.load("greenhouse-77"), applications.digest(app)), 5)
    applications.save(applications.load("greenhouse-77"), APPLIED)
    assert board.card()["closed"] is False       # it went before that


def test_the_card_keeps_what_became_of_the_last_yes(board):
    """The daily run fills the form in again, and the reason would be gone with it."""
    board.ready()
    app = applications.load("greenhouse-77")
    applications.approve(app, applications.digest(app))
    applications.withdraw(app, "It has changed.")
    assert (board.card()["why"], board.card()["last"]) == ("It has changed.", "")
    applications.save(applications.save(app, OPEN), READY)
    assert (board.card()["why"], board.card()["last"]) == ("", "It has changed.")


def test_the_list_says_being_sent_only_while_somebody_is(board, monkeypatch):
    def tag():
        return board.client.get("/api/jobs").json()["rows"][0]["application"]
    shown = board.ready()["shown"]
    there, go = board.hold()
    sending = board.post("send", shown=shown)
    assert there.wait(10) and tag() == APPROVED
    go.set()
    board.ended(sending)
    app = applications.load("greenhouse-77")
    applications.save(app, SENDING)
    board.server.data.record_row_status(rows := board.server.state_sync.board_rows(board.tracker), rows[0], "Evaluated")
    assert tag() == UNCONFIRMED                  # the board went down after "go"
    monkeypatch.setattr(applications, "held_elsewhere", lambda: True)
    assert tag() == SENDING                      # a terminal has it


def test_a_job_the_employer_posted_again(board):
    """One row, two applications: the card and the list both go by the newer, until one was sent."""
    board.ready()
    old = applications.load("greenhouse-77")
    applications.save(old, BY_HAND, "The posting is closed.")
    applications.save({**applications.new("greenhouse-88"), **{k: v for k, v in old.items() if k not in ("id", "ref", "rev")}}, READY)
    (applications.folder("greenhouse-88") / "resume.pdf").write_bytes(b"x")

    def both():
        rows = board.server.state_sync.board_rows(board.tracker)
        application_card.flag(board.co, rows)
        return application_card.of_row(board.co, rows[0])["id"], rows[0]["application"]
    assert both() == ("greenhouse-88", READY)
    applications.save(applications.load("greenhouse-77"))
    later = (applications.folder("greenhouse-88") / applications.RECORD).stat().st_mtime + 1
    os.utime(applications.folder("greenhouse-77") / applications.RECORD, (later, later))     # some clocks are coarse
    assert both() == ("greenhouse-77", "")
    (applications.folder("greenhouse-88") / applications.SENT).write_text("2026-12-29T10:00:00")
    assert both()[0] == "greenhouse-88"


# ── pictures and files ───────────────────────────────────────────────────────

def test_a_link_is_to_the_picture_it_was_made_for(board):
    card = board.ready()
    r = board.client.get(card["pictures"]["filled"])
    assert (r.status_code, r.content, r.headers["content-type"]) == (200, b"a picture", "image/jpeg")
    assert r.headers["cache-control"] == "no-store" and r.headers["content-disposition"].startswith("inline")
    r = board.client.get(card["files"][0]["url"])
    assert r.headers["content-disposition"] == "attachment; filename*=utf-8''Pat%20Doe%20-%20Resume.pdf"
    assert "globex" not in card["pictures"]["filled"] and "77" not in card["pictures"]["filled"].split("?")[0].replace(
        applications.load("greenhouse-77")["ref"], "")
    (applications.folder("greenhouse-77") / "filled.jpg").write_bytes(b"another")
    assert board.client.get(card["pictures"]["filled"]).status_code == 404
    assert board.card()["pictures"]["filled"] != card["pictures"]["filled"]


def test_no_link_leads_anywhere_else(board):
    card = board.ready()
    ref, v = card["pictures"]["filled"].split("/")[4], card["pictures"]["filled"].split("?")[1]
    for path in (f"{ref}/application.json", f"{ref}/SENT", f"{ref}/..%2Fself-identification.json", f"greenhouse-77/filled?{v}",
                 f"{'0' * 16}/filled", f"{ref}/filled", f"{ref}/cover"):
        assert board.client.get(f"/api/application/file/{path}").status_code == 404, path


# ── who may ──────────────────────────────────────────────────────────────────

@pytest.fixture
def hosted(board, monkeypatch):
    s = board.server
    for name, value in {s.UI_LAN_ENV: "1", s.UI_PASSWORD_ENV: LAN_PASSWORD, s.UI_ALLOWED_HOSTS_ENV: "testserver",
                        s.UI_REMOTE_OWNER_ENV: OWNER_LOGIN}.items():
        monkeypatch.setenv(name, value)
    return lambda login: TestClient(s.app, client=LAN_PEER, headers={
        **_basic(LAN_PASSWORD), **({s.OWNER_LOGIN_HEADER: login} if login else {})})


@pytest.mark.parametrize("login", [None, "someone-else"], ids=["a-viewer", "another-login"])
def test_nobody_else_sees_or_does_anything(board, hosted, login):
    c = hosted(login)
    for what, body in POSTS.items():
        assert board.post(what, c, **body).status_code == 403, what
    for url in ("/api/application/1", f"/api/application/file/{'0' * 16}/filled"):
        assert c.get(url).status_code == 403, url
    assert applications.names() == [] and not applications.stopped()


def test_the_owner_may(board, hosted):
    c = hosted(OWNER_LOGIN)
    for what, body in POSTS.items():
        assert board.post(what, c, **body).status_code not in (401, 403, 404), what
    assert c.get("/api/application/1", params=ROW).status_code == 200
    assert not {"application-btn", "stop-btn"} & set(c.get("/api/capabilities").json()["mode"]["hide"])


def test_the_owner_is_told_a_board_has_nowhere_to_fill_in(board, hosted, monkeypatch):
    monkeypatch.undo()                           # the real readiness, over the same environment
    gaps = features.application_gaps(board.co, hosted=True, root=board.tmp)
    assert [(g.limit, g.blocks) for g in gaps] == [(features.NO_FORMS, True)] and gaps[0].message.endswith("Ask whoever runs this server.")


def test_a_board_whose_form_filler_is_a_service(board, hosted, monkeypatch, tmp_path):
    monkeypatch.undo()
    monkeypatch.setenv("UI_REMOTE_OWNER", OWNER_LOGIN)
    (board.co / "cv.md").write_text("# Pat Doe", encoding="utf-8")
    at = tmp_path / "socket"
    monkeypatch.setenv(form_runner.SOCKET_ENV, str(at))

    def gaps(**how):
        return [(g.code, g.who, g.limit) for g in features.application_gaps(board.co, hosted=True, root=board.tmp, **how)]
    missing = [(features.FORM_FILLER, features.ADMIN, "")]
    assert gaps() == missing
    at.write_text("")                            # there, and nobody behind it, which only `hosted check` finds out
    assert gaps() == [] and gaps(ask=True) == missing
    if os.name == "posix" and os.getuid():
        at.chmod(0o400)
        assert gaps() == missing
        at.chmod(0o600)
    search = board.tmp / "config" / "search.yml"
    was = search.read_text(encoding="utf-8")
    search.write_text("searches: []\n", encoding="utf-8")
    [gap] = features.application_gaps(board.co, hosted=True, root=board.tmp)
    assert (gap.code, gap.who) == (features.NEVER_APPLY, features.ADMIN) and "never_apply" in gap.fix
    assert gap.message.endswith("Ask whoever runs this server.") and "search.yml" not in gap.message
    search.write_text("filter: [", encoding="utf-8")
    [gap] = features.application_gaps(board.co, hosted=True, root=board.tmp)
    assert gap.message.endswith("Ask whoever runs this server.")
    search.write_text(was, encoding="utf-8")
    report = features.report(board.co, hosted=True, root=board.tmp)["application"]
    assert report["available"] and report["missing"] == []
    [gap] = features.report(board.co, hosted=True, root=board.tmp, for_admin=True)["application"]["missing"]
    assert gap["code"] == features.FORM_FILLER and "didn't answer" in gap["fix"]
    assert str(at) in gap["fix"] and "whoever" not in gap["fix"]      # it is read by whoever runs the server
    monkeypatch.setitem(sys.modules, "pipeline.apply_form", None)     # no yaml, say
    monkeypatch.delattr("pipeline.apply_form")
    assert gaps() == [] and gaps(ask=True) == missing


def test_the_check_says_what_the_settings_leave_to_the_person(desk, monkeypatch, capsys, tmp_path):  # noqa: F811
    from pipeline import hosted as command
    monkeypatch.setattr(features, "application_gaps", lambda *a, **k: [])
    monkeypatch.setenv("CAREER_OPS_PATH", str(desk.co))
    said = []
    for more in ("", "  prepare: true\n"):
        (desk.tmp / "config" / "search.yml").write_text(
            "filter:\n  never_apply: []\napplications:\n  per_day: 5\n" + (more and "  hidden_check: send\n" + more), encoding="utf-8")
        command.check(desk.tmp)
        said.append([line for line in capsys.readouterr().out.splitlines() if "(applications: " in line])
    assert [len(each) for each in said] == [2, 0]


def test_an_owners_browser_is_never_started_in_the_boards_own_process(desk, monkeypatch):  # noqa: F811
    monkeypatch.setenv("UI_REMOTE_OWNER", OWNER_LOGIN)
    monkeypatch.setattr(apply_form.subprocess, "Popen", lambda *a, **k: pytest.fail("a browser was started"))
    with pytest.raises(Refused, match="Ask whoever runs this server"):
        apply_form._run({"url": FORM}, "read")


def test_the_form_filler_is_given_no_keys(desk, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GEMINI_API_KEY", "a-key")
    monkeypatch.setattr(apply_form, "RUNNER", (sys.executable, "-c", "import json, os; print(json.dumps("
                        "{'event': 'hello', 'protocol': 1})); print(json.dumps({'event': 'done', 'outcome': 'read', 'names': list(os.environ)}))"))
    names = apply_form._run({"url": FORM}, "read")["done"]["names"]
    assert "PATH" in names and "GEMINI_API_KEY" not in names


def test_what_a_copy_still_needs(desk, monkeypatch):  # noqa: F811
    def codes():
        return [g.code for g in features.application_gaps(desk.co, hosted=False, root=desk.tmp)]
    (desk.co / "cv.md").write_text("# Pat Doe", encoding="utf-8")
    monkeypatch.setattr(features, "_importable", lambda module: False)
    assert codes() == [features.FORM_FILLER]
    monkeypatch.setattr(features, "_importable", lambda module: True)
    assert codes() == []
    desk.settings.write_text("filter: {}\n", encoding="utf-8")
    assert codes() == [features.NEVER_APPLY]


# ── two windows, and the last moment ─────────────────────────────────────────

def test_an_older_window_cannot_undo_a_newer_one(desk):  # noqa: F811
    desk.filler(NAME, WHY)
    app = desk.ready()
    older = json.loads(json.dumps(app))
    job = apply_form.job_for_row(desk.row())
    [item] = [i for i in apply_form.sort_out(desk.co, job, app) if i["label"] == "Why Globex?"]
    apply_form.answer(desk.co, job, app, item, "The newer answer.")
    with pytest.raises(Refused, match="another window"):
        apply_form.agree({**older, "asks": [{"text": "x"}]}, "x")
    assert applications.load(app["id"])["rev"] == app["rev"]


@pytest.mark.parametrize("meanwhile,says", [
    (lambda desk: desk.settings.write_text(SETTINGS.replace("[Initech]", "[Globex]"), encoding="utf-8"), "never-apply"),
    (lambda desk: desk.board(("Globex", "Data Engineer", FORM, "SKIP")), "SKIP"),
    (lambda desk: applications.stop(), "stopped"),
    (lambda desk: applications.withdraw(applications.load("greenhouse-77")), "another window")],
    ids=["never-apply", "skipped", "stopped", "taken back"])
def test_what_changes_while_the_form_is_being_filled_in_to_be_sent(desk, monkeypatch, meanwhile, says):  # noqa: F811
    filler = desk.filler()
    app = desk.ready()

    def run(app, mode, *, ready=None, **job):
        meanwhile(desk)
        return filler(app, mode, ready=ready, **job)
    monkeypatch.setattr(apply_form, "_run", run)
    with pytest.raises(Refused, match=says):
        desk.send(app)
    assert filler.sent == 0 and applications.sent_at(app["id"]) == "" and applications.load(app["id"])["state"] == READY


def test_an_employer_put_on_the_list_by_the_name_its_form_goes_by(desk, monkeypatch):  # noqa: F811
    filler = desk.filler(company="Hooli")
    app = desk.ready()
    apply_form.agree(app, app["asks"][0]["text"])
    app = apply_form.fill_in(desk.co, app)

    def run(app, mode, *, ready=None, **job):
        desk.settings.write_text(SETTINGS.replace("[Initech]", "[Hooli]"), encoding="utf-8")
        return filler(app, mode, ready=ready, **job)
    monkeypatch.setattr(apply_form, "_run", run)
    with pytest.raises(Refused, match="Hooli is on your never-apply list"):
        desk.send(app)
    assert filler.sent == 0


# ── My answers ───────────────────────────────────────────────────────────────

HOME = {"street": "", "city": "Dallas", "state": "TX", "zip": "", "country": "United States", "zone": ""}
SPONSOR = q("sponsor", "Will you now or in the future require sponsorship?", "choice", options=["Yes", "No"])


def _keep(c, fact, value):
    return c.post("/api/usual-answers", json={"fact": fact, "value": value})


def test_my_answers_are_kept_shown_and_forgotten(board, capsys):
    r = board.client.get("/api/usual-answers")
    assert r.headers["cache-control"] == "no-store" and {f["value"] for f in r.json()["facts"]} == {None}
    assert _keep(board.client, "home", HOME).status_code == 200
    facts = {f["id"]: f for f in _keep(board.client, "work", {"status": "any"}).json()["facts"]}
    assert facts["home"]["value"] == HOME and facts["work"]["value"] == {"status": "any"}
    assert _keep(board.client, "about", {"gender": "man"}).json()["about"][1]["value"] == "man"
    facts = {f["id"]: f for f in _keep(board.client, "work", None).json()["facts"]}
    assert facts["work"]["value"] is None
    said = "".join(capsys.readouterr())
    assert not re.search(r"\b(?:Dallas|man|any)\b", said)


@pytest.mark.parametrize("fact,value,says", [
    ("work", {"status": "any"}, "Save where you live first."), ("home", {**HOME, "city": ""}, "City"), ("about", {"gender": "x"}, "Choose"),
    ("about", {"shoe": "9"}, "Choose")])
def test_an_answer_refused_is_a_sentence(board, fact, value, says):
    r = _keep(board.client, fact, value)
    assert r.status_code == 409 and says in r.json()["detail"]


def test_my_answers_that_cant_be_read_say_so(board):
    applications.DIR.mkdir(parents=True, exist_ok=True)
    (applications.DIR / "usual-answers.json").write_text("{", encoding="utf-8")
    assert board.client.get("/api/usual-answers").status_code == 409 and _keep(board.client, "adult", {"yes": True}).status_code == 409


def test_the_card_says_which_answers_came_from_there(board):
    needed = board.ready(NAME, SPONSOR, place="Dallas, TX")["items"][1]
    assert (needed["state"], needed["source"], needed["near"]) == ("needed", "", {"fact": "work", "text": ""})
    _keep(board.client, "home", HOME)
    _keep(board.client, "work", {"status": "any"})
    card = board.card()
    assert (card["items"][1]["state"], card["items"][1]["answer"], card["items"][1]["source"]) == ("filled", "No", "work")
    assert card["items"][0]["source"] == "" and not card["waiting"]


def test_what_they_say_on_the_card_is_not_said_to_be_from_my_answers(board):
    _keep(board.client, "home", HOME)
    _keep(board.client, "work", {"status": "any"})
    board.ready(NAME, SPONSOR, place="Dallas, TX")
    card = board.post("answer", id="sponsor", question=SPONSOR["label"], answer="Yes").json()
    assert (card["items"][1]["answer"], card["items"][1]["source"]) == ("Yes", "")


def test_a_sent_card_says_nothing_of_todays_answers(board):
    _keep(board.client, "home", HOME)
    _keep(board.client, "work", {"status": "any"})
    pay = q("pay", "What are your salary expectations?")
    board.ready(NAME, SPONSOR, {**pay, "required": False}, place="Dallas, TX")
    app = applications.load("greenhouse-77")
    for state, says in ((READY, ("work", True)), (APPLIED, ("", False))):
        app["state"] = state
        items = [application_card._item(app, i) for i in apply_form.sort_out(board.co, apply_form.job_for_row(board.row()), app)]
        assert (items[1]["source"], bool(items[2]["near"])) == says


def test_a_privacy_notice_on_an_open_card_follows_what_they_say(board):
    """It waits for nothing else, so without this nothing on the card would say to go on."""
    line = "By applying, you acknowledge that you have read our Privacy Policy."
    assert board.ready(NAME, words=["Apply", "Data Engineer", line])["waiting"]
    for value, waiting in (({"yes": True}, False), (None, True)):
        _keep(board.client, "privacy", value)
        card = board.card()
        assert (card["waiting"], card["asks"][0]["agreed"], card["asks"][0]["usual"]) == (waiting, not waiting, not waiting)
    _keep(board.client, "privacy", {"yes": True})
    assert board.ended(board.post("fill"))["status"] == "done" and board.card()["state"] == "ready"
    assert applications.load("greenhouse-77")["agreed"] == [line]


def test_only_the_owner_sees_or_changes_my_answers(board, hosted):
    for login in (None, "someone-else"):
        assert hosted(login).get("/api/usual-answers").status_code == 403 and _keep(hosted(login), "adult", {"yes": True}).status_code == 403
    c = hosted(OWNER_LOGIN)
    assert _keep(c, "adult", {"yes": True}).status_code == 200 and c.get("/api/usual-answers").status_code == 200
    assert "answers-btn" not in c.get("/api/capabilities").json()["mode"]["hide"]
    assert "answers-btn" in hosted(None).get("/api/capabilities").json()["mode"]["hide"]
