"""The daily run filling in application forms (pipeline/packets.py) and the messages about
them (pipeline/notices.py): which roles become one, what an earlier day left is taken on
with, and that nothing is sent, said twice or named. The form filler is the stand-in of
tests/test_apply_form.py, one for each posting."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from pipeline import (application_card, applications, apply_form, apply_kit, employer_posting, form_answers, form_runner,
                      kit_files, never_apply, notices, packets, state_sync)
from pipeline.app import features
from pipeline.applications import APPROVED, BY_HAND, OPEN, READY, SENDING, UNCONFIRMED, Refused
from tests.test_apply_form import NAME, RESUME, Filler, desk, q  # noqa: F401 - a fixture

BOARD = "https://board.example"
ON = "filter:\n  never_apply: [Initech]\napplications:\n  prepare: true\n  hidden_check: send\n"
WORK = q("question_9", "Are you authorized to work in the United States?", "list", options=["Yes", "No"])
WORKED = q("question_8", "Have you worked here before?", "list", options=["Yes", "No"])
NOT_THERE = {"outcome": "not_sent", "why": "slow"}


def _form(n):
    return f"https://job-boards.greenhouse.io/co{n}/jobs/{n}"


@pytest.fixture
def daily(desk, monkeypatch):  # noqa: F811
    """`role(n, company)` puts a role on the board with a form of its own, `run()` is a
    day's run, and `said` what Discord was sent, by day."""
    d = SimpleNamespace(co=desk.co, desk=desk, rows={}, forms={}, built=[], current=set(), broken=set(), said=[], asleep=[],
                        discord=204)
    desk.settings.write_text(ON, encoding="utf-8")
    monkeypatch.setattr(features, "kit_gaps", lambda co, hosted: [])
    importable = features._importable
    monkeypatch.setattr(features, "_importable", lambda name: name == "playwright" or importable(name))
    monkeypatch.setattr(packets.screen, "classify_liveness_each", lambda jobs, url_of, **k: iter(()))
    monkeypatch.setattr(packets.time, "sleep", d.asleep.append)
    monkeypatch.setenv(notices.WEBHOOK_ENV, "https://discord.example/x")
    monkeypatch.setenv(notices.BOARD_URL_ENV, BOARD + "/")

    def role(n, company=None, *questions, url=None, status="Evaluated", title="Data Engineer", **how):
        company = company or f"Co {n}"
        d.rows[n] = (company, title, url or _form(n), status)
        if f"greenhouse-{n}" not in d.forms:
            d.forms[f"greenhouse-{n}"] = Filler(*(questions or (NAME, RESUME)), **{"company": company, "title": title, **how})
        write()
        return d.forms[f"greenhouse-{n}"]

    def write():
        desk.board(*[d.rows[n] for n in sorted(d.rows)])
    d.role, d.write = role, write
    monkeypatch.setattr(apply_form, "_run", lambda app, mode, **job: d.forms[app["id"]](app, mode, **job))
    profile = desk.tmp / "handoff" / "PROFILE.md"            # a résumé older than this is out of date
    profile.parent.mkdir()
    profile.write_text("# Pat Doe\n", encoding="utf-8")
    os.utime(profile, (1, 1))
    build = apply_kit.build

    def built(co, root, row, **how):
        d.built.append(row["company"])
        if row["company"] in d.broken:
            raise RuntimeError(f"the AI refused {row['company']}")
        d.current.add((row["company"], row["role"]))
        return build(co, root, row, **how)
    monkeypatch.setattr(apply_kit, "build", built)
    monkeypatch.setattr(apply_kit, "would_spend", lambda co, row, **k: (row["company"], row["role"]) not in d.current)

    def urlopen(req, timeout=None):
        d.said[-1].append(json.loads(req.data)["content"])

        class Reply:
            __enter__ = lambda self: SimpleNamespace(status=d.discord)  # noqa: E731
            __exit__ = lambda self, *a: False  # noqa: E731
        return Reply()

    def run(limit=5, **how):
        d.said.append([])
        d.code = packets.run(d.co, desk.tmp, limit=limit, owner=False, urlopen=urlopen, **how)
        return d.said[-1]

    def by_hand():
        rows = state_sync.board_rows(desk.tracker)
        packets.flag(d.co, rows)
        return [r["company"] for r in rows if r["packet"] == "ready"]

    def later(app_id, seconds):
        """The record as it would be had it last moved on that long ago."""
        app = applications.load(app_id)
        app["history"][-1]["at"] = (datetime.now().astimezone() - timedelta(seconds=seconds)).isoformat(timespec="seconds")
        applications._write(applications.folder(app_id) / applications.RECORD, app)
    d.run, d.by_hand, d.later = run, by_hand, later
    d.app = lambda n: applications.load(f"greenhouse-{n}")
    d.row = lambda n: next(r for r in state_sync.board_rows(desk.tracker) if r["num"] == str(sorted(d.rows).index(n) + 1))
    d.sent = lambda: sum(form.sent for form in d.forms.values())
    return d


def _link(app):
    return f"{BOARD}/?application={app['ref']}"


def _answer(d, n, label, said):
    app, job = d.app(n), apply_form.job_for_row(d.row(n))
    item = next(i for i in apply_form.sort_out(d.co, job, app) if i["label"] == label)
    apply_form.answer(d.co, job, app, item, said)


def _approve(d, n):
    app = d.app(n)
    return applications.approve(app, applications.digest(app))


# ── which roles, and what is said ────────────────────────────────────────────

def test_off_unless_asked_for(daily):
    daily.desk.settings.write_text("filter:\n  never_apply: []\n", encoding="utf-8")
    form = daily.role(1)
    said = daily.run()
    assert form.runs == [] and daily.by_hand() == ["Co 1"] and applications.names() == []
    assert said == ["1 role is ready to apply to by hand.\nhttps://board.example/#ready"]


def test_a_form_it_can_fill_in_waits_for_a_yes_and_the_rest_are_packets(daily):
    form = daily.role(1)
    daily.role(2, url="https://careers.example/2")
    said = daily.run()
    app = daily.app(1)
    assert app["state"] == READY and form.modes() == ["read", "prepare"] and daily.sent() == 0
    assert daily.by_hand() == ["Co 2"] and sorted(daily.built) == ["Co 1", "Co 2"]
    assert said == ["1 application is waiting for you.\n1 role is ready to apply to by hand.\nhttps://board.example/#ready",
                    f"{notices.FILLED_IN}\n{_link(app)}"]
    assert application_card.by_ref(app["ref"])["id"] == "greenhouse-1" and daily.asleep == [1]


def test_one_that_needs_answers_says_how_many(daily):
    daily.role(1, None, NAME, RESUME, WORKED)
    daily.role(2, None, NAME, RESUME, WORKED, WORK, words=["Apply", JD_AGREE])
    said = daily.run()
    assert daily.app(1)["state"] == daily.app(2)["state"] == OPEN
    assert sorted(line.split("\n")[0] for line in said[1:]) == [
        "An application needs 3 answers from you.", "An application needs an answer from you."]


JD_AGREE = "By applying, you agree to the terms of the Acme talent pool."


def test_each_is_announced_once_and_costs_nothing_the_next_day(daily):
    form = daily.role(1)
    daily.run()
    said = daily.run()
    assert said == ["1 application is waiting for you.\nhttps://board.example/#ready"]
    assert form.modes() == ["read", "prepare"] and daily.built == ["Co 1"] and daily.code == 0


def test_a_message_discord_did_not_take_goes_out_the_next_day(daily):
    daily.role(1)
    daily.discord = 500
    daily.run()
    daily.discord = 204
    assert daily.run()[1:] == [f"{notices.FILLED_IN}\n{_link(daily.app(1))}"]
    assert len(daily.run()) == 1


def test_no_message_says_so_to_nobody(daily):
    daily.role(1)
    assert daily.run(notify=False) == [] and daily.app(1)["state"] == READY
    assert len(daily.run()) == 2                 # and it is still to be said


def test_no_more_wait_than_may_be_sent_in_a_day(daily):
    daily.desk.settings.write_text(ON + "  per_day: 2\n", encoding="utf-8")
    for n in range(1, 5):
        daily.role(n)
    said = daily.run()
    assert said[0].startswith("2 applications are waiting for you.\n")
    started = applications.names()
    assert len(started) == 2 and len(daily.by_hand()) == 2
    said = daily.run()
    assert applications.names() == started
    assert said[0].startswith("2 applications are waiting for you, so no new ones were filled in.")
    # One skipped makes room for the next.
    n = int(started[0].split("-")[1])
    daily.role(n, status="SKIP")
    daily.run()
    assert len(applications.names()) == 3 and f"Co {n}" not in daily.by_hand()


def test_one_the_person_has_approved_takes_a_place_too(daily):
    daily.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    daily.role(1)
    daily.run()
    _approve(daily, 1)
    daily.role(2)
    said = daily.run()
    assert applications.names() == ["greenhouse-1"] and daily.app(1)["state"] == APPROVED
    assert "waiting" not in said[0] and daily.by_hand() == ["Co 2"]


def test_the_packets_being_full_does_not_keep_a_form_from_being_filled_in(daily, monkeypatch):
    looked, asked = [], ["Co 6"]
    monkeypatch.setattr(packets, "_closed", lambda co, job: looked.append(job.company))
    monkeypatch.setattr(apply_kit, "_ask_first", lambda co, job: "A recruiter." if job.company in asked else "")
    for n in (1, 2, 3):
        daily.role(n, url=f"https://careers.example/{n}")
    daily.role(4)
    daily.role(5, None, read={"outcome": "not_sent", "why": "login"})
    daily.role(6)
    daily.role(7, None, prepare=NOT_THERE)
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    said = daily.run(limit=1)
    assert daily.app(4)["state"] == READY and daily.by_hand() == ["Co 1"] and "decision" not in said[0]
    # The rest cost nothing: not a look at the posting, nor a kit where the form can't be filled in.
    assert daily.app(5)["state"] == BY_HAND and "Co 5" not in daily.built and looked == ["Co 1", "Co 4", "Co 5", "Co 7"]


def _in_order(candidates):
    """Equal scores and dates come in the order of the board."""
    return lambda rows, jobs: sorted(candidates(rows, jobs), key=lambda pair: int(pair[0]["num"]))


def test_the_number_of_forms_opened_in_a_day_has_an_end(daily):
    daily.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    for n in range(1, 6):
        daily.role(n, None, read={"outcome": "not_sent", "why": "login"})
    daily.run()
    assert sum(len(form.runs) for form in daily.forms.values()) == 2


def test_only_failures_in_a_row_mean_the_form_filler_is_broken(daily, monkeypatch):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    for n in (1, 2, 4, 5, 7):
        daily.role(n, None, read=NOT_THERE)
    daily.role(3)
    daily.role(6, None, read={"outcome": "not_sent", "why": "login"})
    daily.role(8)
    said = daily.run()
    assert daily.app(3)["state"] == daily.app(8)["state"] == READY and "couldn't be filled in" not in said[0]


def test_a_form_that_opens_but_never_fills_in_is_such_a_failure_too(daily):
    for n in range(1, 5):
        daily.role(n, None, prepare=NOT_THERE)
    said = daily.run()
    assert len(applications.names()) == packets.MAX_FAILURES and "Forms couldn't be filled in today." in said[0]
    assert len(daily.by_hand()) == 4


def test_nothing_is_opened_for_one_that_is_closed_or_needs_a_decision(daily, monkeypatch):
    first, second = daily.role(1), daily.role(2)
    monkeypatch.setattr(apply_kit, "_ask_first", lambda co, job: "A recruiter." if job.company == "Co 1" else "")
    monkeypatch.setattr(apply_kit, "_employer", lambda co, job: {"closed": job.company == "Co 2"})
    daily.run()
    assert first.runs == second.runs == [] and daily.built == []


def test_a_posting_the_form_filler_finds_closed_is_no_packet(daily):
    form = daily.role(1, None, read={"outcome": "not_sent", "why": "closed"})
    for _ in range(2):
        daily.run()
        assert daily.by_hand() == [] and daily.built == [] and form.modes() == ["read"]


def test_a_role_found_on_a_job_board_is_opened_at_its_employers(daily, monkeypatch):
    """And nowhere else: its own link is never handed to the form filler."""
    found = "https://www.linkedin.com/jobs/view/4000000001"
    form = daily.role(1, url=found)
    looked = []

    def look(co, jobs, *, owner):
        looked.extend(j.url for j in jobs)
        employer_posting._save(co, jobs[0], employer_posting.Posting(
            employer_posting.CONFIRMED, url=_form(1), checked=datetime.now(timezone.utc).isoformat()))
    monkeypatch.setattr(packets, "_look_up", look)
    daily.run()
    assert looked == [found] and form.modes() == ["read", "prepare"] and daily.app(1)["url"] == _form(1)


@pytest.mark.employer_lookup
def test_the_employers_are_asked_in_one_go(daily, monkeypatch, capsys):
    """The best roles, and those under way, before anything is picked; and a failure there costs nothing."""
    asked = []

    def find(co, jobs, areas, *, public_only):
        asked.append([j.company for j in jobs])
        if len(asked) > 1:
            raise RuntimeError("Globex can't be asked")
    monkeypatch.setattr(employer_posting, "find", find)
    monkeypatch.setattr(packets, "LOOKUPS", 1)
    daily.role(1)
    daily.role(2)
    daily.run()
    daily.run()
    assert len(asked[0]) == 1 and len(asked[1]) == 3 and daily.app(1)["state"] == daily.app(2)["state"] == READY
    assert "Globex" not in "".join(capsys.readouterr())


# ── what an earlier day left ─────────────────────────────────────────────────

def test_an_answer_given_since_fills_the_others_in(daily):
    """An answer they save for one form is theirs for every form."""
    waiting = q("question_5", "How many years of Python do you have?")
    for n in (1, 2):
        daily.role(n, None, NAME, RESUME, waiting)
    daily.run()
    assert daily.app(2)["state"] == OPEN
    _answer(daily, 1, waiting["label"], "Three.")
    said = daily.run()
    assert daily.app(1)["state"] == daily.app(2)["state"] == READY and len(said) == 1


def test_one_that_was_cut_short_is_carried_on_an_hour_later(daily):
    daily.role(1, None, NAME, RESUME, WORKED)
    daily.broken.add("Co 1")
    said = daily.run()
    assert daily.app(1)["state"] == OPEN and not daily.app(1)["kit"]
    assert len(said) == 1 and "New ones couldn't be prepared today." in said[0] and daily.code == 1
    daily.broken.clear()
    daily.run()                                  # the board could be at it this very minute
    assert not daily.app(1)["kit"] and daily.by_hand() == []
    daily.later("greenhouse-1", packets.CUT_SHORT + 60)
    assert daily.run()[1:] == [f"An application needs an answer from you.\n{_link(daily.app(1))}"]
    assert daily.app(1)["kit"] and daily.app(1)["why"] == ""


def test_a_form_that_would_not_fill_in_is_tried_again(daily):
    form = daily.role(1, None, prepare=NOT_THERE)
    said = daily.run()
    assert daily.app(1)["state"] == OPEN and daily.by_hand() == ["Co 1"] and len(said) == 1    # nothing says "needs 0 answers"
    form.on_prepare = None
    daily.run()
    assert daily.app(1)["state"] == READY and daily.by_hand() == []


def test_one_that_never_fills_in_stays_a_packet_and_takes_a_place(daily):
    daily.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    daily.role(1, None, prepare=NOT_THERE)
    daily.role(2)
    for _ in range(3):
        daily.run()
        assert set(daily.by_hand()) == {"Co 1", "Co 2"} and applications.names() == ["greenhouse-1"]
    assert daily.built == ["Co 1", "Co 2"] or daily.built == ["Co 2", "Co 1"]


def test_one_whose_posting_closed_no_longer_waits_and_makes_room(daily, monkeypatch):
    daily.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    daily.role(1)
    daily.run()
    daily.role(2)
    monkeypatch.setattr(apply_kit, "_employer", lambda co, job: {"closed": job.company == "Co 1"})
    said = daily.run()
    assert daily.app(2)["state"] == READY and said[0].startswith("1 application is waiting for you.\n") and daily.by_hand() == []


def test_one_the_page_turns_away_at_the_last_step_is_a_packet_the_same_day(daily):
    form = daily.role(1, None, NAME, RESUME, WORKED)
    daily.run()
    _answer(daily, 1, WORKED["label"], "No")
    form.on_prepare = {"outcome": "not_sent", "why": "login"}
    said = daily.run()
    assert daily.app(1)["state"] == BY_HAND and daily.by_hand() == ["Co 1"] and "application" not in said[0]


def test_a_resume_that_is_out_of_date_and_cannot_be_made_again(daily):
    """No LibreOffice, say. It is said on the card, and not a reason to fill the form in every day."""
    form = daily.role(1)
    daily.run()
    os.utime(daily.desk.tmp / "handoff" / "PROFILE.md")
    assert application_card.card(daily.co, daily.row(1))["outdated"] is True
    daily.run()
    assert form.modes() == ["read", "prepare"]
    _approve(daily, 1)                           # the page has no "Start again" now
    assert application_card.card(daily.co, daily.row(1))["outdated"] is False


def test_a_new_resume_goes_into_the_ones_that_wait(daily):
    form = daily.role(1)
    daily.run()
    old = daily.app(1)["files"]["resume"]["sha"]
    job = apply_form.job_for_row(daily.row(1))
    assert application_card.card(daily.co, daily.row(1))["outdated"] is False
    (kit_files.kit_dir(daily.co, job.url, job.role) / kit_files.RESUME_PDF).write_bytes(b"%PDF another")
    assert application_card.card(daily.co, daily.row(1))["outdated"] is True
    said = daily.run()
    app = daily.app(1)
    assert app["state"] == READY and app["files"]["resume"]["sha"] != old and form.modes() == ["read", "prepare", "prepare"]
    assert len(said) == 1


def test_a_kit_that_cannot_be_rebuilt_leaves_the_application_as_it_was(daily):
    daily.role(1)
    daily.run()
    before = daily.app(1)
    daily.current.clear()
    daily.broken.add("Co 1")
    daily.run()
    assert daily.app(1) == before and daily.code == 0


def test_the_persons_own_answers_are_never_lost(daily):
    """And a day with nothing new for it leaves the record alone, whoever has it open."""
    daily.role(1, None, NAME, RESUME, WORKED, WORK)
    daily.run()
    _answer(daily, 1, WORKED["label"], "No")
    before = daily.app(1)
    daily.current.clear()
    daily.run()
    assert before["given"] and daily.app(1) == before


def test_one_changed_on_the_board_meanwhile_is_left_as_they_have_it(daily, monkeypatch):
    daily.role(1)
    with_kit, done = apply_form.with_kit, []

    def meanwhile(co, row, app, **how):
        """They press Carry on while the daily run is building the kit."""
        if not done:
            done.append(None)
            done.append(apply_form.prepare(co, row))
        return with_kit(co, row, app, **how)
    monkeypatch.setattr(apply_form, "with_kit", meanwhile)
    said = daily.run()
    assert daily.app(1)["rev"] == done[1]["rev"] and daily.app(1)["state"] == READY
    assert daily.by_hand() == [] and said[0].startswith("1 application is waiting for you.")


# ── the person's to do by hand ───────────────────────────────────────────────

def test_a_setting_changed_since_brings_the_form_back(daily):
    daily.desk.settings.write_text(ON.replace("hidden_check: send", "hidden_check: stop"), encoding="utf-8")
    form = daily.role(1)
    said = daily.run()
    assert daily.app(1)["state"] == BY_HAND and daily.by_hand() == ["Co 1"]
    assert "The forms opened today check for bots out of sight" in said[0] and "hidden_check" in said[0]
    said = daily.run()
    assert form.modes() == ["read"] and "out of sight" not in said[0]
    daily.desk.settings.write_text(ON, encoding="utf-8")
    daily.run()
    assert daily.app(1)["state"] == READY and daily.by_hand() == []


def test_what_the_page_ruled_out_stays_theirs(daily):
    form = daily.role(1, None, read={"outcome": "not_sent", "why": "login"})
    daily.run()
    daily.run()
    assert form.modes() == ["read"] and daily.by_hand() == ["Co 1"] and daily.built == ["Co 1"]


def test_also_when_our_own_rule_had_kept_it_first(daily):
    daily.desk.settings.write_text(ON.replace("hidden_check: send", "hidden_check: stop"), encoding="utf-8")
    form = daily.role(1)
    daily.run()
    daily.desk.settings.write_text(ON, encoding="utf-8")
    form.on_read = {"outcome": "not_sent", "why": "login"}
    daily.run()
    daily.run()
    assert form.modes() == ["read", "read"]


@pytest.mark.parametrize("login,said", [(False, True), (True, False)])
def test_the_setting_is_named_only_when_it_stood_in_every_forms_way(daily, login, said):
    daily.desk.settings.write_text(ON.replace("hidden_check: send", "hidden_check: stop"), encoding="utf-8")
    daily.role(1)
    daily.role(2, None, **({"read": {"outcome": "not_sent", "why": "login"}} if login else {}))
    assert ("out of sight" in daily.run()[0]) is said


def test_a_form_it_cannot_fill_in_is_known_before_a_kit_is_paid_for(daily):
    daily.role(1, None, NAME, RESUME, q("ssn", "Social Security Number"))
    daily.role(2)
    daily.run(limit=1)
    app = daily.app(1)
    assert app["state"] == BY_HAND and not app["kit"] and "Social Security" in app["why"]


# ── one job, one application ─────────────────────────────────────────────────

@pytest.mark.parametrize("on", [True, False])
def test_an_employer_on_the_list_is_left_out_whatever_the_board_calls_it(daily, on):
    form = daily.role(1, "Globex")
    form.form["company"] = "Initech"
    daily.run()
    assert daily.app(1)["state"] == BY_HAND and "never-apply" in daily.app(1)["why"]
    if not on:
        daily.desk.settings.write_text("filter:\n  never_apply: [Initech]\n", encoding="utf-8")
    daily.run()
    assert form.modes() == ["read"] and daily.built == [] and daily.by_hand() == []
    card = application_card.card(daily.co, daily.row(1))
    assert "never-apply" in card["refused"]


@pytest.mark.parametrize("added", ["Vandelay", "Co 1"])
def test_an_employer_added_to_the_list_since(daily, monkeypatch, added):
    """By the name on the form, or on the board: it no longer waits, and isn't offered."""
    daily.role(1, "Co 1").form["company"] = "Vandelay"
    daily.run(notify=False)
    assert daily.app(1)["kit"]
    daily.desk.settings.write_text(ON.replace("Initech", added), encoding="utf-8")
    listed = never_apply.listed
    monkeypatch.setattr(never_apply, "listed", lambda cfg=None, root=daily.desk.tmp: listed(cfg, root))
    assert daily.run() == [] and daily.by_hand() == []


def test_two_openings_of_one_title_are_one_job(daily):
    daily.role(1, "Acme")
    daily.role(2, "Acme")
    daily.run()
    assert len(applications.names()) == 1 and daily.by_hand() == []


def test_the_same_posting_under_another_title_that_was_applied_to_by_hand(daily):
    form = daily.role(1, "Acme", status="Applied")
    daily.rows[2] = ("Acme", "Data Engineer, Platform", _form(1) + "?gh_src=x", "Evaluated")
    daily.write()
    daily.run()
    assert daily.by_hand() == [] and form.runs == []


def test_one_job_applied_to_on_two_boards_counts_once_against_its_employer(daily):
    for n in (1, 2):
        daily.role(n, "Acme", url=f"https://careers.example/{n}", status="Applied")
    daily.role(3, "Acme", url="https://careers.example/3", title="Platform Person")
    daily.run()
    assert daily.by_hand() == ["Acme"]


def test_one_that_may_have_been_sent_is_not_offered_from_a_link_nobody_can_place(daily):
    daily.role(1, "Acme", ends={"outcome": "unconfirmed", "why": "no_answer", "page": "", "picture": ""})
    daily.run()
    _approve(daily, 1)
    apply_form.send(daily.co, "greenhouse-1")
    daily.role(2, "Acme", url="https://www.linkedin.com/jobs/view/4000000002")
    daily.run()
    assert daily.by_hand() == []


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("ends", ["confirmed", "unconfirmed"])
def test_a_job_that_was_sent_is_not_offered_on_another_row(daily, on, ends):
    form = daily.role(1, "Acme", ends={"outcome": ends, "why": "no_answer", "page": "", "picture": ""})
    daily.run()
    _approve(daily, 1)
    apply_form.send(daily.co, "greenhouse-1")
    daily.rows[1] = ("Acme", "Data Engineer", _form(1), "Evaluated")          # the board's own write failed, say
    daily.rows[2] = ("Acme", "Data Engineer, Platform", _form(1) + "?gh_src=x", "Evaluated")
    daily.write()
    if not on:
        daily.desk.settings.write_text("filter:\n  never_apply: []\n", encoding="utf-8")
    daily.run()
    assert daily.by_hand() == [] and form.sent == 1 and form.modes() == ["read", "prepare", "send"]


@pytest.mark.parametrize("theirs,offered", [("Evaluated", False), ("SKIP", False), ("Discarded", True)])
def test_the_other_row_of_a_job_under_way(daily, theirs, offered):
    """Skipped, they said no to the job. Its posting closed, this one may be live."""
    daily.role(1, "Acme")
    daily.run()
    ref = daily.app(1)["ref"]
    daily.rows[1] = ("Acme", "Data Engineer", _form(1), theirs)
    daily.rows[2] = ("Acme", "Data Engineer, Platform", _form(1) + "?gh_src=x", "Evaluated")
    daily.write()
    daily.run()
    app = daily.app(1)
    assert (app["role"] == "Data Engineer, Platform") is offered and app["ref"] == ref and daily.by_hand() == []


def test_only_one_row_of_a_job_whose_form_wont_fill_in_is_a_packet(daily, monkeypatch):
    form = daily.role(1, "Acme", prepare=NOT_THERE)
    daily.run()
    daily.rows[2] = ("Acme", "Data Engineer, Platform", _form(1) + "?gh_src=x", "Evaluated")
    daily.write()
    first = packets.candidates
    monkeypatch.setattr(packets, "candidates", lambda *a: _in_order(first)(*a)[::-1])
    daily.run()
    rows = state_sync.board_rows(daily.desk.tracker)
    packets.flag(daily.co, rows)
    assert [r["role"] for r in rows if r["packet"]] == ["Data Engineer"] and form.modes() == ["read", "prepare", "prepare"]


def test_one_applied_to_by_hand_on_another_board_is_not_taken_further(daily):
    daily.role(1, "Acme")
    daily.run(notify=False)
    daily.rows[2] = ("Acme", "Data Engineer", "https://www.linkedin.com/jobs/view/4000000002", "Applied")
    daily.write()
    assert daily.run() == [] and daily.by_hand() == []
    # And a yes to it asks about that first.
    _approve(daily, 1)
    app = apply_form.send(daily.co, "greenhouse-1")
    assert app["state"] == OPEN and daily.sent() == 0
    assert "already applied" in app["asks"][0]["text"]


# ── when something is wrong ──────────────────────────────────────────────────

def test_a_form_filler_that_fails_costs_nobody_their_packet(daily):
    for n in range(1, 6):
        daily.role(n, None, read=NOT_THERE)
    said = daily.run()
    assert sum(len(form.runs) for form in daily.forms.values()) == packets.MAX_FAILURES
    assert len(daily.by_hand()) == 5 and "Forms couldn't be filled in today. The log says why." in said[0]
    assert applications.names() == [] and daily.code == 0


def test_a_record_nobody_can_read_stops_the_forms_and_not_the_day(daily):
    daily.role(1)
    daily.run()
    (applications.folder("greenhouse-1") / applications.RECORD).write_text("{", encoding="utf-8")
    form = daily.role(2)
    said = daily.run()
    assert form.runs == [] and daily.by_hand() == ["Co 2"]        # and nothing for the one that may have been sent
    assert "Forms couldn't be filled in today." in said[0]


@pytest.mark.parametrize("limit,said", [("", True), ("no_forms", False)])
def test_a_form_filler_that_is_missing(daily, monkeypatch, limit, said):
    gap = features.Gap("form_filler", "you", "It isn't installed.", limit=limit)
    monkeypatch.setattr(features, "application_gaps", lambda co, hosted, root: [gap])
    form = daily.role(1)
    [text] = daily.run()
    assert form.runs == [] and daily.by_hand() == ["Co 1"] and ("Forms couldn't be filled in" in text) is said


@pytest.mark.parametrize("settings", ["applications:\n  prepare: true\n", ON + "  per_day: lots\n"])
def test_settings_nothing_can_be_sent_by(daily, settings):
    daily.desk.settings.write_text(settings, encoding="utf-8")
    form = daily.role(1)
    [text] = daily.run()
    assert "Forms couldn't be filled in today." in text and daily.by_hand() == ["Co 1"] and form.runs == []


def test_the_switch_holds_the_daily_run_too(daily):
    daily.role(1)
    daily.run(notify=False)
    form = daily.role(2)
    applications.stop()
    [text] = daily.run()
    assert text.startswith("Applications are stopped, so no forms were filled in.") and form.runs == []
    applications.resume()
    assert len(daily.run()) == 3


def test_a_dead_ai_is_said_beside_what_is_ready(daily):
    daily.role(1, url="https://careers.example/1")
    daily.run()
    for n in range(2, 7):
        daily.role(n, url=f"https://careers.example/{n}")
        daily.broken.add(f"Co {n}")
    [text] = daily.run()
    assert "1 role is ready to apply to by hand, none of them new." in text or "ready to apply" not in text
    assert "New ones couldn't be prepared today. The log says why." in text and daily.code == 1


def test_a_day_that_made_only_applications_is_no_failure(daily):
    daily.role(1)
    daily.role(2, url="https://careers.example/2")
    daily.broken.add("Co 2")
    [text, _] = daily.run()
    assert "couldn't be prepared" not in text and daily.code == 0


# ── how one they approved ended ──────────────────────────────────────────────

def test_a_yes_that_was_lost_is_taken_back_and_said(daily):
    daily.desk.settings.write_text(ON.replace("prepare: true", "prepare: false"), encoding="utf-8")
    daily.role(1)
    app = apply_form.prepare(daily.co, daily.row(1))
    applications.approve(app, applications.digest(app))
    assert daily.run() == [] and daily.app(1)["state"] == APPROVED             # it may still be waiting its turn
    daily.later("greenhouse-1", applications.LONGEST_WAIT + form_runner.MAX_SECONDS + 60)
    assert daily.run() == [f"{notices.NOT_SENT}\n{_link(app)}"]
    assert daily.app(1)["state"] == READY and daily.app(1)["why"] == applications.LOST
    assert daily.run() == [] and daily.sent() == 0
    daily.desk.settings.write_text(ON, encoding="utf-8")
    assert len(daily.run()) == 1                 # it is counted, and not announced as if it were new
    job = apply_form.job_for_row(daily.row(1))
    (kit_files.kit_dir(daily.co, job.url, job.role) / kit_files.RESUME_PDF).write_bytes(b"%PDF another")
    assert len(daily.run()) == 1 and daily.app(1)["why"] == ""      # nor once it was filled in again


def test_one_cut_off_while_it_was_sent_is_said_once(daily):
    daily.role(1)
    daily.run()
    app = _approve(daily, 1)
    applications.begin(app, 5)
    assert daily.app(1)["state"] == SENDING
    said = daily.run()
    assert daily.app(1)["state"] == UNCONFIRMED and daily.by_hand() == []
    assert said == [f"{notices.AFTER_A_YES[UNCONFIRMED]}\n{_link(app)}"] and daily.run() == []


def test_after_sending(daily, monkeypatch):
    """What the board's own process says once a send has ended."""
    said = []
    monkeypatch.setattr(notices, "send", lambda text, **k: said.append(text) or True)
    form = daily.role(1)

    def go(ends=None, **form_):
        form.ends, form.form = ends or form.ends, {**form.form, **form_}
        said.clear()
        app = apply_form.prepare(daily.co, daily.row(1))
        applications.approve(app, applications.digest(app))
        return app

    app = go()
    applications.withdraw(app, apply_form.TOOK_BACK)
    notices.after_sending("greenhouse-1")
    assert said == []                            # by their own hand
    app = go()
    applications.stop()
    notices.after_sending("greenhouse-1")
    applications.resume()
    assert said == []                            # and again
    go()
    form.form["seen"] = "v2"
    apply_form.send(daily.co, "greenhouse-1")
    for _ in range(2):
        notices.after_sending("greenhouse-1")
    assert said == [f"{notices.NOT_SENT}\n{_link(app)}"]
    form.form["seen"] = "v1"                     # another yes, another day, and the same thing happens to it
    go()
    applications.withdraw(applications.load("greenhouse-1"), "It has changed.")
    applications.keep_told("greenhouse-1", notices.about(daily.app(1))[0])
    daily.later("greenhouse-1", -100)
    notices.after_sending("greenhouse-1")
    assert said == [f"{notices.NOT_SENT}\n{_link(app)}"]
    go({"outcome": "not_sent", "why": "refused", "page": "", "picture": ""})
    apply_form.send(daily.co, "greenhouse-1")
    notices.after_sending("greenhouse-1")
    assert said == [f"{notices.AFTER_A_YES[BY_HAND]}\n{_link(app)}"]


def test_nothing_is_said_of_one_that_was_sent_as_it_should_or_that_they_moved_on(daily):
    daily.role(1)
    daily.run()
    _approve(daily, 1)
    apply_form.send(daily.co, "greenhouse-1")
    assert notices.about(daily.app(1)) == ("", "") and daily.run() == []
    daily.role(2, ends={"outcome": "unconfirmed", "why": "no_answer", "page": "", "picture": ""})
    daily.run()
    _approve(daily, 2)
    apply_form.send(daily.co, "greenhouse-2")
    daily.role(2, status="Applied")
    assert daily.run() == []


def test_a_board_with_no_channel_says_nothing(daily, monkeypatch, capsys):
    monkeypatch.setenv(notices.WEBHOOK_ENV, "")
    notices.after_sending("greenhouse-1")
    assert capsys.readouterr().out == ""
    monkeypatch.setenv(notices.WEBHOOK_ENV, "https://discord.example/x")
    notices.after_sending("greenhouse-1")        # no such record

    def broken(app):
        raise RuntimeError("Globex")
    monkeypatch.setattr(notices, "about", broken)
    monkeypatch.setattr(applications, "load", lambda app_id: {"id": app_id})
    notices.after_sending("greenhouse-1")
    out = capsys.readouterr().out
    assert "RuntimeError" in out and "greenhouse" not in out and "Globex" not in out


# ── nobody else learns anything ──────────────────────────────────────────────

def test_no_message_and_no_line_on_the_screen_names_anyone(daily, capfd):
    daily.role(1, "Globex", NAME, RESUME, WORKED)
    daily.role(2, "Acme", read=NOT_THERE)
    daily.role(3, "Hooli")
    daily.role(4, "Vandelay", url="https://careers.example/4")
    daily.broken.add("Vandelay")
    said = " ".join(daily.run()) + "".join(capfd.readouterr())
    for private in ("Globex", "Acme", "Hooli", "Vandelay", "Data Engineer", "greenhouse", "4.4", "worked here"):
        assert private not in said
    assert "Globex" in (daily.co / packets.PACKETS_LOG).read_text(encoding="utf-8")


def test_the_switch_that_asks_for_it(tmp_path):
    (tmp_path / "config").mkdir()
    shared, local = tmp_path / "config" / "search.yml", tmp_path / "config" / "search.local.yml"

    def say(path, text):
        path.write_text(text, encoding="utf-8")
        return apply_form.prepares(tmp_path)
    assert apply_form.prepares(tmp_path) is False
    assert say(shared, "searches: []\n") is False
    assert say(shared, "applications: {prepare: 'yes'}\n") is False
    assert say(shared, "applications: {prepare: true}\n") is True
    assert say(local, "searches: []\n") is True
    assert say(local, "applications: {prepare: false}\n") is False
    assert say(local, "applications: [\n") is True               # which read_rules refuses to go by


def test_the_kit_drafts_are_no_answers(daily):
    """One waits for their yes to the draft, and is told of as needing it."""
    daily.role(1, None, NAME, RESUME, q("question_1", "Why Globex?"))
    job = apply_form.job_for_row(daily.row(1))
    folder = kit_files.kit_dir(daily.co, job.url, job.role)
    folder.mkdir(parents=True)
    (folder / kit_files.QUESTIONS_JSON).write_text(json.dumps({"role": job.role, "questions": [
        {"id": "x", "label": "Why Globex?", "hint": "", "kind": "text", "options": [], "required": True, "by": form_answers.DRAFT,
         "answer": "Three years of Python.", "basis": "Python for three years"}]}), encoding="utf-8")
    assert daily.run()[1].startswith("An application needs an answer from you.")


def test_a_wait_for_the_board_that_is_too_long(daily, monkeypatch):
    """Another form is being sent: the day goes on without filling any in."""
    def busy(*a, **k):
        raise Refused(applications.BUSY)
    daily.role(1)
    daily.run()
    monkeypatch.setattr(applications, "one_at_a_time", busy)
    daily.role(2)
    assert "Forms couldn't be filled in today." in daily.run()[0] and daily.by_hand() == ["Co 2"]
