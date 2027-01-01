"""Auto on the board: the server's loop that sends (pipeline/app/server.py), the routes
behind its panel, and what the card and the list say. Which application may go is
tests/test_auto_apply.py's, whose board and clock are used here; the panel in a real
browser is tests/test_application_page.py's."""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from pipeline import application_card, applications, apply_form, auto_apply, notices, packets, state_sync, usual_answers, wordings  # noqa: E402
from pipeline.applications import APPLIED, APPROVED, BY_HAND, OPEN, READY, SENDING, UNCONFIRMED, Refused  # noqa: E402
from pipeline.app import features  # noqa: E402
from tests.test_application_card import hosted  # noqa: E402, F401 - a fixture
from tests.test_app_server import OWNER_LOGIN  # noqa: E402
from tests.test_apply_form import NAME, RESUME, desk  # noqa: E402, F401 - a fixture
from tests.test_auto_apply import NOON, auto  # noqa: E402, F401 - a fixture
from tests.test_daily_applications import ON, WORK, WORKED, _approve, _form, _link, daily  # noqa: E402, F401 - a fixture

_pause = threading.Event().wait                  # the daily run's fixture has `time.sleep` do nothing
HOME = {"street": "12 Elm Street", "city": "Dallas", "state": "TX", "zip": "75201", "country": "United States"}
GAP = features.Gap("form_filler", "admin", "The form filler isn't running.")


@pytest.fixture
def board(auto, monkeypatch):  # noqa: F811
    """The server over that board. `tick()` is one look of its loop and answers what the
    panel then says of it, `meanwhile(do)` has `do` happen as the form is filled in, just
    before it would go, and `yeses(n)` is how often Auto said yes to one."""
    from pipeline.app import server
    monkeypatch.setattr(server, "_tasks", type(server._tasks)())
    monkeypatch.setattr(server, "_work_running", None)
    monkeypatch.setattr(server, "_auto_look", {"at": "", "wrong": ""})
    monkeypatch.setattr(server, "_auto_settled", False)
    monkeypatch.setattr(server, "_cards_opened", {})
    gaps, client, real = [], TestClient(server.app, base_url="http://localhost"), notices.send

    def missing(co, *, hosted, root, ask=False):
        return [gap for gap, when_asked in gaps if ask or not when_asked]
    monkeypatch.setattr(features, "application_gaps", missing)
    monkeypatch.setattr(notices, "send", lambda text, urlopen=None: (       # the daily run brings its own
        real(text, urlopen=urlopen) if urlopen else auto.told.append(text) or auto.taken))

    def tick():
        server._auto_tick()
        return server._auto_look["wrong"]

    def meanwhile(do):
        run = apply_form._run

        def slow(app, mode, *, ready=None, **job):
            def last(event):
                do()
                ready(event)
            return run(app, mode, ready=ready and last, **job)
        monkeypatch.setattr(apply_form, "_run", slow)

    def who(n):
        return {"num": auto.d.row(n)["num"], "company": f"Co {n}", "role": "Data Engineer", "url": _form(n)}

    def post(what, n=1, **body):
        r = client.post(f"/api/application/{what}", json={**who(n), **body})
        assert r.status_code == 200, r.text
        return r.json()

    def card(n=1):
        r = client.get(f"/api/application/{who(n)['num']}", params={k: v for k, v in who(n).items() if k != "num"})
        assert r.status_code == 200, r.text
        return r.json()

    def yeses(n=1):
        return sum(was["state"] == APPROVED and was.get("by") == "auto" for was in auto.d.app(n)["history"])

    def save(**changes):
        return client.post("/api/auto", json={"changes": changes})
    return SimpleNamespace(**{**vars(auto), "server": server, "client": client, "gaps": gaps, "tick": tick, "meanwhile": meanwhile,
                              "post": post, "card": card, "yeses": yeses, "save": save, "auto": auto})


# ── the loop ─────────────────────────────────────────────────────────────────

def test_each_look_sends_one_the_best_first(board):
    forms = [board.ready(n) for n in (1, 2)]
    board.edit("| 2 | 2026-12-01 | Co 2 | Data Engineer | 4.4/5", "| 2 | 2026-12-01 | Co 2 | Data Engineer | 4.9/5")
    assert board.tick() == "" and [form.sent for form in forms] == [0, 1]
    app = board.d.app(2)
    assert (app["state"], app["by"], board.d.row(2)["status"]) == (APPLIED, "auto", "Applied")
    assert board.told == [f"{notices.WENT}\n{_link(app)}"]
    assert board.tick() == "" and [form.sent for form in forms] == [1, 1]
    assert board.tick() == "" and [form.sent for form in forms] == [1, 1] and len(board.told) == 2
    assert board.server._auto_look["at"] == NOON.isoformat(timespec="seconds")


def _busy(board):
    board.server._tasks.create("application", "another fill")


def _elsewhere(board):
    board.patch.setattr(applications, "held_elsewhere", lambda: True)


def _unreadable(board):
    applications.folder("greenhouse-50").mkdir()
    (applications.folder("greenhouse-50") / applications.RECORD).write_text("{", encoding="utf-8")


BUSY = "Another application is being filled in or sent. It looks again in a minute."
NOTHING_GOES = {
    "switched off": (lambda board: board.save(on=False), ""),
    "stopped": (lambda board: applications.stop(), ""),
    "no form filler": (lambda board: board.gaps.append((GAP, False)), GAP.message),
    "a form filler that doesn't answer": (lambda board: board.gaps.append((GAP, True)), GAP.message),
    "another one here": (_busy, BUSY),
    "another one in a terminal": (_elsewhere, BUSY),
    "its card was just opened": (lambda board: board.card(), ""),
    "time to look first": (lambda board: board.on(hold_minutes=30), ""),
    "outside the hours": (lambda board: board.later(hours=9), ""),
    "the day's limit": (lambda board: board.on(per_day=0), ""),
    "a record that can't be read": (_unreadable, "output/applications/greenhouse-50/application.json can't be read, so nothing is sent "
                                                 "until it is put right."),
    "settings that can't be read": (lambda board: (applications.DIR / applications.AUTO).write_text("{", encoding="utf-8"),
                                    "Auto's settings (output/applications/auto.json) can't be read, so nothing is sent, by Auto or by you, "
                                    "until they are put right."),
}


@pytest.mark.parametrize("name", NOTHING_GOES)
def test_each_of_these_has_it_send_nothing_and_give_no_yes(board, name):
    change, says = NOTHING_GOES[name]
    form = board.ready()
    change(board)
    assert board.tick() == says
    assert form.sent == board.yeses() == 0 and form.modes() == ["read", "prepare"] and board.d.app(1)["state"] == READY


def test_and_with_none_of_them_it_goes(board):
    form = board.ready()
    assert board.tick() == "" and form.sent == board.yeses() == 1


def test_one_whose_card_was_opened_goes_ten_minutes_later_and_another_meanwhile(board):
    first, second = board.ready(1), board.ready(2)
    goes = board.card()["auto"]["goes"]
    board.tick()
    assert (first.sent, second.sent) == (0, 1)
    board.later(minutes=9)
    board.tick()
    assert first.sent == 0
    board.later(minutes=1)
    assert board.clock[0].isoformat(timespec="seconds") == goes              # what the card said
    board.tick()
    assert first.sent == 1


def test_one_whose_card_is_opened_while_the_form_filler_is_asked_is_left_too(board):
    form, cards = board.ready(), []

    def missing(co, *, hosted, root, ask=False):
        if ask and not cards:
            cards.append(board.card())
        return []
    board.patch.setattr(features, "application_gaps", missing)
    assert board.tick() == "" and cards and form.sent == 0
    board.later(minutes=10)
    board.tick()
    assert form.sent == 1


def test_a_yes_that_comes_to_nothing_leaves_the_board_free(board):
    form, yes = board.ready(), auto_apply.say_yes

    def once(co, app_id):
        board.patch.setattr(auto_apply, "say_yes", yes)
        raise Refused("It isn't waiting to go any more.")
    board.patch.setattr(auto_apply, "say_yes", once)
    assert board.tick() == "It isn't waiting to go any more." and form.sent == 0
    assert board.tick() == "" and form.sent == 1


def test_nobody_is_told_that_one_goes_while_there_is_no_form_filler(board):
    board.on(hold_minutes=60)
    board.ready()
    board.gaps.append((GAP, False))
    assert board.tick() == GAP.message and board.told == []


def test_a_message_that_cannot_be_noted_is_not_sent_every_minute(board):
    board.on(hold_minutes=60)
    form = board.ready()
    (applications.folder("greenhouse-1") / applications.TOLD).mkdir()
    for _ in range(90):
        board.tick()
        board.later(minutes=1)
    assert len(board.told) == 2 and form.sent == 0 and board.server._auto_look["wrong"]


def test_the_time_to_look_is_said_and_then_it_goes(board):
    board.on(hold_minutes=60)
    form = board.ready()
    board.tick()
    [said] = board.told
    assert "goes by itself at about 13:00" in said and form.sent == 0
    board.later(minutes=60)
    board.tick()
    assert form.sent == 1 and board.told[1:] == [f"{notices.WENT}\n{_link(board.d.app(1))}"]


def test_a_message_that_discord_does_not_take_is_on_the_panel(board):
    board.on(hold_minutes=60)
    board.ready()
    board.auto.taken = False
    assert board.tick() == auto_apply.NOT_TAKEN and board.client.get("/api/auto").json()["look"]["wrong"] == auto_apply.NOT_TAKEN


AT_THE_LAST_MOMENT = {
    "Don't send this one": (lambda board: board.post("withdraw"), apply_form.TOOK_BACK),
    "Stop applications": (lambda board: board.client.post("/api/application/stop", json={"stopped": True}), applications.HELD_BACK),
    "Auto switched off": (lambda board: board.save(on=False), applications.AUTO_OFF),
    "a name on the never-apply list": (lambda board: board.save(never=["Co 1"]), "never-apply list"),
    "an answer changed": (lambda board: board.client.post("/api/usual-answers", json={"fact": "work", "value": WORK_NO}).raise_for_status(),
                          applications.ANSWERS_CHANGED),
}
WORK_YES, WORK_NO = ({"status": status, "in": "US"} for status in (wordings.ANY, wordings.NEEDS))


@pytest.mark.parametrize("name", AT_THE_LAST_MOMENT)
def test_what_the_person_does_while_it_is_filled_in_stops_it(board, name):
    """Between Auto's yes and the moment it would go: it was filled in, and nothing left."""
    do, says = AT_THE_LAST_MOMENT[name]
    usual_answers.save(board.co, "home", HOME)
    usual_answers.save(board.co, "work", WORK_YES)
    form = board.ready(1, NAME, RESUME, WORK)
    board.meanwhile(lambda: do(board))
    assert board.tick() == ""
    assert form.sent == 0 and form.modes()[-1] == "send" and not applications.sent_at("greenhouse-1")
    app = board.d.app(1)
    assert app["state"] == READY and says in app["why"] and board.yeses() == 1


def test_the_same_with_nothing_done_goes(board):
    usual_answers.save(board.co, "home", HOME)
    usual_answers.save(board.co, "work", WORK_YES)
    form = board.ready(1, NAME, RESUME, WORK)
    board.meanwhile(lambda: None)
    board.tick()
    assert form.sent == 1


def test_a_code_entered_on_the_board_while_auto_sends(board):
    """The day's last one, so nothing may be held to the limit again before the code goes."""
    board.on(per_day=1, per_week=1)
    form = board.ready(1, codes=1)
    look = threading.Thread(target=board.tick)
    look.start()
    for _ in range(1000):
        if apply_form._codes and (card := board.card())["state"] == "code":
            break
        _pause(0.01)
    assert card["by"] == "auto" and card["task"]["doing"] == "send"
    board.post("code", code="AB12 cd34")
    look.join(10)
    assert form.given[0][0] == "AB12cd34" and form.sent == 1 and board.d.app(1)["state"] == APPLIED
    assert "emailed you a code" in board.told[0]


def test_a_crash_ends_one_look_and_names_nobody(board, monkeypatch, capsys):
    form = board.ready()
    monkeypatch.setattr(auto_apply, "next_one", lambda *a, **k: {}["Co 1"])
    assert board.tick() == "Something went wrong as it looked. The log says what kind of error it was."
    out = "".join(capsys.readouterr())
    assert "(KeyError)" in out and "Co 1" not in out.split("[auto]")[1] and form.sent == 0


# ── the start, and the loop itself ───────────────────────────────────────────

def _cut_off(board, state=SENDING):
    """As a server that was killed leaves it."""
    app = _approve(board.d, 1)
    if state == SENDING:
        applications.begin(app, 9)


@pytest.mark.parametrize("on", [True, False])
def test_what_a_stopped_server_left_is_put_right_and_said_at_the_start(board, on):
    board.ready()
    _cut_off(board)
    board.on(on=on)
    board.tick()
    app = board.d.app(1)
    assert (app["state"], app["why"]) == (UNCONFIRMED, applications.CUT_OFF)
    assert board.told == [f"{notices.AFTER_A_YES[UNCONFIRMED]}\n{_link(app)}"]
    board.tick()
    assert len(board.told) == 1


def test_a_yes_nobody_acts_on_is_taken_back_at_the_start_only_once_it_is_old(board):
    board.ready()
    board.on(on=False)
    _cut_off(board, APPROVED)
    board.tick()
    assert board.d.app(1)["state"] == APPROVED and board.told == []
    board.later(hours=3)
    board.tick()
    assert board.d.app(1)["state"] == APPROVED   # the board may be about to send it
    board.server._auto_settled = False
    board.tick()
    assert (board.d.app(1)["state"], board.d.app(1)["why"]) == (READY, applications.LOST) and len(board.told) == 1


def test_autos_own_yes_is_taken_back_at_the_start_however_new_and_it_goes(board):
    form = board.ready()
    auto_apply.say_yes(board.co, "greenhouse-1")
    board.later(minutes=1)
    board.tick()
    assert form.sent == 1 and board.d.app(1)["state"] == APPLIED


def test_a_start_while_the_daily_run_is_at_it_is_tried_again(board, monkeypatch):
    board.ready()
    _cut_off(board)
    with monkeypatch.context() as m:
        m.setattr(applications, "settle", lambda **how: (_ for _ in ()).throw(Refused(applications.BUSY)))
        assert board.tick() == BUSY and board.d.app(1)["state"] == SENDING
    board.tick()
    assert board.d.app(1)["state"] == UNCONFIRMED


def test_a_board_with_no_applications_is_left_alone(board):
    (applications.DIR / applications.AUTO).unlink()
    before = sorted(applications.DIR.rglob("*"))
    assert board.tick() == "" and sorted(applications.DIR.rglob("*")) == before and board.server._auto_look["at"]


def test_the_loop_runs_for_as_long_as_the_server_does(board, monkeypatch):
    form = board.ready()
    monkeypatch.setattr(board.server, "_AUTO_EVERY", 0.05)
    look, looks = board.server._auto_tick, []

    def tick():
        looks.append(threading.current_thread())
        look()
    monkeypatch.setattr(board.server, "_auto_tick", tick)
    with TestClient(board.server.app, base_url="http://localhost"):
        for _ in range(500):
            if form.sent and len(looks) > 2:
                break
            _pause(0.01)
    assert form.sent == 1 and len(set(looks)) == 1 and looks[0].daemon
    looks[0].join(5)
    n = len(looks)
    _pause(0.2)
    assert not looks[0].is_alive() and len(looks) == n


def test_a_look_reads_the_board_once_however_many_are_ready(board):
    """Each reading of it takes a moment, and it looks every minute."""
    reads, rows = [], state_sync.board_rows
    board.patch.setattr(state_sync, "board_rows", lambda path: reads.append(1) or rows(path))
    for most in (1, 4):
        for n in range(1, most + 1):
            board.ready(n)
        reads.clear()
        going, wrong = auto_apply.in_line(board.d.co, applications.auto(), NOON)
        assert len(going) == most and not wrong and len(reads) == 1
    reads.clear()
    with apply_form.one_reading():               # a send at that moment, in its own thread, reads it afresh
        apply_form._rows(board.d.co)
        sending = threading.Thread(target=apply_form._rows, args=(board.d.co,))
        sending.start()
        sending.join()
    assert len(reads) == 2
    auto_apply.refuse(board.d.co, board.d.app(1))
    assert len(reads) > 1                        # and again when one is about to go


# ── the routes ───────────────────────────────────────────────────────────────

def test_how_much_is_kept_ready_is_set_on_the_board(board):
    url, asked = "/api/ready", {"limit": None, "min_score": 4.2}
    r = board.client.get(url)
    assert board.client.get("/api/capabilities").json()["packets"] is False
    board.d.run()
    assert board.client.get("/api/capabilities").json()["packets"] is True
    assert r.headers["cache-control"] == "no-store"
    assert r.json() == {"limit": 5, "min_score": 4.0, "per_employer": 2, "lowest": 4.0, "places": None, "forms": 5}
    board.patch.setenv(packets.LIMIT_ENV, "12")
    assert [board.client.get(url).json()[k] for k in ("limit", "forms")] == [12, 5]          # as before there was a setting
    assert board.client.post(url, json={"changes": asked}).json() == {**r.json(), **asked, "forms": None}
    r = board.client.post(url, json={"changes": {"per_employer": 9, "limit": 0}})
    assert r.status_code == 409 and "from 1 to 500" in r.json()["detail"] and packets.settings()["per_employer"] == 2
    settings = board.d.desk.settings
    settings.write_text(ON + "  per_day: 3\n", encoding="utf-8")
    assert [board.client.get(url).json()[k] for k in ("places", "forms")] == [3, 3]
    settings.write_text("filter: [", encoding="utf-8")
    assert board.client.get(url).json()["places"] is None


def test_only_the_owner_sees_or_sets_how_much_is_kept_ready(board, hosted):  # noqa: F811
    url = "/api/ready"
    for login in (None, "someone-else"):
        c = hosted(login)
        assert c.get(url).status_code == c.post(url, json={"changes": {"limit": 1}}).status_code == 403
        assert "ready-bar" in c.get("/api/capabilities").json()["mode"]["hide"]
    c = hosted(OWNER_LOGIN)
    assert c.get(url).json()["limit"] == 5 and c.post(url, json={"changes": {"limit": 1}}).json()["limit"] == 1


def test_the_panels_page_and_a_save(board, monkeypatch):
    monkeypatch.delenv("PUSH_ON_REFRESH", raising=False)
    board.ready()
    r = board.client.get("/api/auto")
    page = r.json()
    assert r.headers["cache-control"] == "no-store" and page["going"] == 1 and page["settings"]["on"]
    assert (page["messages"], page["pushes"], page["look"]) == (True, False, {"at": "", "wrong": ""})
    monkeypatch.setenv("PUSH_ON_REFRESH", "true")
    monkeypatch.setenv(notices.WEBHOOK_ENV, "")
    page = board.save(per_day=2, hours=[8, 20]).json()
    assert (page["messages"], page["pushes"], page["day_limit"], page["settings"]["hours"]) == (False, True, 2, [8, 20])
    assert applications.auto()["per_day"] == 2 and applications.auto()["per_week"] == 10


def test_the_panel_names_those_that_go_and_says_why_none_ever_will(board):
    for n in (1, 2):
        board.ready(n)
    page = board.client.get("/api/auto").json()
    assert page["going"] == 2 and page["goes"] == [
        {"company": f"Co {n}", "role": "Data Engineer", "ref": board.d.app(n)["ref"]} for n in (1, 2)]
    assert (page["prepares"], page["resume"]) == (True, True)
    applications.stop()
    page = board.client.get("/api/auto").json()
    assert (page["going"], page["goes"], page["halted"]) == (0, [], "Applications are stopped.")
    board.own.unlink()
    settings = board.d.desk.settings
    settings.write_text(ON.replace("prepare: true", "prepare: false"), encoding="utf-8")
    page = board.client.get("/api/auto").json()
    assert (page["prepares"], page["resume"]) == (False, False)
    board.own.with_suffix(".md").write_text("# Pat Doe\n", encoding="utf-8")      # made into a PDF when it is needed
    board.patch.setenv("RESUME_PATH", str(board.own.with_suffix(".md")))
    settings.write_text("filter: [", encoding="utf-8")
    page = board.client.get("/api/auto").json()
    assert (page["prepares"], page["resume"]) == (None, True) and page["halted"]


@pytest.mark.parametrize("changes,says", [({"per_day": 99}, "from 0 to 50"), ({"hold_minutes": None}, "from 0 to 10080"),
                                          ({"since": "x"}, "out of date"), ({"nothing": 1}, "out of date")])
def test_a_save_that_will_not_do_says_why_and_keeps_nothing(board, changes, says):
    before = applications.auto()
    r = board.save(per_week=3, **changes)
    assert r.status_code == 409 and says in r.json()["detail"] and applications.auto() == before


def test_settings_that_cannot_be_read_are_said(board):
    (applications.DIR / applications.AUTO).write_text("{", encoding="utf-8")
    for r in (board.client.get("/api/auto"), board.save(on=False)):
        assert r.status_code == 409 and "Auto's settings" in r.json()["detail"]
    assert board.client.get("/api/capabilities").json()["auto"] is False


def test_only_the_owner_sees_or_changes_it(board, hosted):  # noqa: F811
    for login in (None, "someone-else"):
        c = hosted(login)
        assert c.get("/api/auto").status_code == c.post("/api/auto", json={"changes": {"on": False}}).status_code == 403
        assert "auto-btn" in c.get("/api/capabilities").json()["mode"]["hide"]
    c = hosted(OWNER_LOGIN)
    assert c.get("/api/auto").status_code == 200 and c.get("/api/capabilities").json()["auto"] is True
    assert c.post("/api/auto", json={"changes": {"on": False}}).json()["settings"]["on"] is False
    caps = c.get("/api/capabilities").json()
    assert caps["auto"] is False and "auto-btn" not in caps["mode"]["hide"]


# ── the card and the list ────────────────────────────────────────────────────

def _rows(board):
    rows = state_sync.board_rows(board.d.desk.tracker)
    application_card.flag(board.co, rows)
    return {row["company"]: row for row in rows}


def test_the_card_says_what_auto_makes_of_it(board):
    board.ready()
    assert (board.card()["by"], board.card()["auto"]["goes"][:16]) == ("", "2026-12-01T12:10")
    card = board.post("withdraw")
    assert card["state"] == "ready" and card["auto"] == {"goes": "", "why": "You kept this one for yourself.", "later": False}
    assert board.d.app(1)["yours"] and _rows(board)["Co 1"]["application"] == "ready"
    board.later(minutes=11)
    assert board.tick() == "" and board.d.app(1)["state"] == READY
    app = board.d.app(1)
    assert applications.approve(app, applications.digest(app)) and apply_form.send(board.co, "greenhouse-1")["state"] == APPLIED
    assert (board.card()["by"], board.card()["auto"]) == ("", auto_apply.NOTHING)


def test_the_list_says_which_go_by_themselves_and_which_wait_for_a_yes(board):
    def goes():
        return {r["company"]: r["application_goes"] for r in board.client.get("/api/jobs").json()["rows"] if r["application"] == READY}
    for n in (1, 2):
        board.ready(n)
    board.save(on=False)
    assert goes() == {"Co 1": False, "Co 2": False}
    board.save(on=True)                          # from before that, so they wait for the person
    assert goes() == {"Co 1": False, "Co 2": False}
    board.ready(3)
    assert goes() == {"Co 1": False, "Co 2": False, "Co 3": True}
    board.on(per_day=0)                          # it goes once that is over
    assert goes()["Co 3"] is True
    with board.patch.context() as patch:
        patch.setattr(auto_apply, "why_not", lambda *a: 1 / 0)
        assert goes()["Co 3"] is False
    [row] = [line for line in board.d.desk.tracker.read_text(encoding="utf-8").splitlines(True) if "| Co 3 |" in line]
    board.edit(row, row + row.replace("| 3 |", "| 9 |", 1))         # two rows for it, so it is never sent
    assert goes()["Co 3"] is False and "has 2 roles for this posting" in board.card(3)["auto"]["why"] and not board.card(3)["auto"]["later"]
    board.edit(row + row.replace("| 3 |", "| 9 |", 1), row)
    assert goes()["Co 3"] is True
    applications.stop()
    assert goes() == {"Co 1": False, "Co 2": False, "Co 3": False}


def test_one_the_person_started_is_never_sent_by_itself(board):
    """Its card says that it goes only when they approve it. The kit then failed."""
    form = board.d.role(1)
    board.d.broken.add("Co 1")
    board.post("start")
    for _ in range(200):
        if not board.server._tasks.running(board.server._APPLICATION):
            break
        _pause(0.05)
    assert board.d.app(1)["state"] == OPEN and not board.d.app(1)["kit"]
    board.d.broken.clear()
    board.later(hours=2)
    assert board.d.run()[0].startswith("1 application is waiting for you.")
    board.tick()
    assert form.sent == 0 and board.d.app(1)["kit"] and not board.d.app(1)["auto"]


def test_the_card_says_whose_resume_it_is(board):
    board.ready(1)
    board.d.role(2, None, NAME, RESUME, WORKED)
    board.d.run()
    assert [(card["own_resume"], next(i["fixed"] for i in card["items"] if i["kind"] == "file")) for card in (board.card(1), board.card(2))] == [
        (True, application_card.OWN_RESUME), (False, application_card.FROM_KIT)]


def test_one_left_for_later_says_so(board):
    board.d.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    for n in (1, 2):
        board.d.role(n, None, NAME, RESUME, WORKED)
    board.d.run()
    assert [board.card(n)["parked"] for n in (1, 2)] == [False, True]


def test_one_auto_sent_says_so(board):
    board.ready()
    board.tick()
    assert (board.card()["state"], board.card()["by"]) == ("applied", "auto")


def test_one_of_autos_that_waits_for_the_day_says_that_and_not_that_it_was_not_sent(board):
    """Why its yes came to nothing is about the day, and is out of date by tomorrow."""
    board.ready()
    board.meanwhile(lambda: board.on(per_day=0))
    board.tick()
    assert board.d.app(1)["why"].startswith(applications.PAUSED)
    card = board.card()
    assert (card["why"], card["last"]) == ("", "") and card["auto"]["later"] and "most in a day is 0" in card["auto"]["why"]
    assert _rows(board)["Co 1"]["application"] == "ready"
    board.on(on=False)
    assert (board.card()["why"], board.card()["auto"]) == ("", auto_apply.NOTHING)


def test_one_that_something_is_wrong_with_still_says_so(board):
    form = board.ready()
    form.form["seen"] = "v2"                     # the employer has changed the form
    board.tick()
    card = board.card()
    assert card["state"] == "open" and card["why"] and card["auto"]["later"] and board.told[-1].startswith(notices.NOT_SENT)


def test_a_card_opens_when_autos_settings_cannot_be_read(board):
    board.ready()
    (applications.DIR / applications.AUTO).write_text("{", encoding="utf-8")
    assert board.card()["auto"] == auto_apply.NOTHING and "Auto's settings" in board.card()["refused"]


@pytest.mark.parametrize("n,company,url,title,tagged", [
    (2, "Co 1", "https://www.linkedin.com/jobs/view/4000000001", "Data Engineer", True),         # the same title there
    (2, "Co One", "https://co1.example/careers?gh_jid=1", "Engineer, Data", True),               # the same posting
    (2, "Co 1", "https://www.linkedin.com/jobs/view/4000000001", "Head of Data", False),
    (2, "Co 2", "https://www.linkedin.com/jobs/view/4000000001", "Data Engineer", False)])
def test_the_same_job_on_another_row_is_tagged_once_it_was_sent(board, n, company, url, title, tagged):
    board.ready()
    board.d.role(n, company, url=url, title=title)
    assert not any(row["sent_already"] for row in _rows(board).values())
    board.go()
    rows = {row["num"]: row for row in board.client.get("/api/jobs").json()["rows"]}
    assert (rows["2"]["sent_already"], rows["1"]["sent_already"]) == (tagged, False)
    assert rows["2"]["application"] == ""
    board.d.role(n, company, url=url, title=title, status="SKIP")
    assert not any(row["sent_already"] for row in _rows(board).values())


def test_the_tag_reads_no_file_for_a_row(board, monkeypatch):
    board.ready()
    board.go()
    for n in range(2, 6):
        board.d.role(n, "Co 1")
    _rows(board)
    read = applications._read
    monkeypatch.setattr(applications, "_read", lambda path: read(path) if path.name == applications.AUTO else pytest.fail("a record was read again"))
    monkeypatch.setattr(application_card.employer_posting, "saved", lambda *a: pytest.fail("a kit was read"))
    rows = state_sync.board_rows(board.d.desk.tracker)
    application_card.flag(board.co, rows)
    assert sum(row["sent_already"] for row in rows) == 4
