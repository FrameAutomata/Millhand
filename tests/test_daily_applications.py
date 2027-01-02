"""The daily run filling in application forms (pipeline/packets.py) and the messages about
them (pipeline/notices.py): which roles become one, what an earlier day left is taken on
with, and that nothing is sent, said twice or named. The form filler is the stand-in of
tests/test_apply_form.py, one for each posting."""
from __future__ import annotations

import dataclasses
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from pipeline import (application_card, applications, apply_form, apply_kit, employer_posting, form_answers, form_runner,
                      kit_files, never_apply, notices, packets, state_sync)
from pipeline.app import features
from pipeline.applications import APPLIED, APPROVED, BY_HAND, OPEN, READY, SENDING, UNCONFIRMED, Refused
from tests.test_apply_form import NAME, RESUME, Filler, desk, q  # noqa: F401 - a fixture

BOARD = "https://board.example"
ON = "searches:\n  - {name: Dallas, location: 'Dallas, TX'}\nfilter:\n  never_apply: [Initech]\napplications:\n  prepare: true\n  hidden_check: send\n"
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


def test_one_they_took_back_still_waits_for_them(daily):
    daily.role(1)
    daily.run()
    _approve(daily, 1)
    applications.keep_back(daily.app(1))
    assert daily.run()[0].startswith("1 application is waiting for you.")


def test_forms_that_never_work_do_not_end_the_day_for_the_others(daily):
    for n in range(1, 4):
        daily.role(n, None, prepare=NOT_THERE)
        daily.run()
    for _ in range(12):
        new = 10 + len(daily.rows)
        daily.role(new)
        daily.run()
        assert daily.app(new)["state"] == READY
        applications.withdraw(daily.app(new))
        daily.role(new, status="SKIP")


@pytest.mark.parametrize("fault", ["read", "prepare"])
def test_nor_does_a_new_one_beside_those_that_failed_before(daily, monkeypatch, fault):
    """One more each day, and the best of the day."""
    monkeypatch.setattr(packets, "candidates", lambda rows, jobs, real=packets.candidates: sorted(
        real(rows, jobs), key=lambda pair: (pair[1].company.startswith("Good"), -int(pair[0]["num"]))))
    for day in range(1, 9):
        daily.role(2 * day, None, **{fault: NOT_THERE})
        daily.role(2 * day + 1, f"Good {day}")
        daily.run()
        app = daily.app(2 * day + 1)
        assert app and app["state"] == READY, day
        applications.withdraw(app)
        daily.role(2 * day + 1, f"Good {day}", status="SKIP")


@pytest.mark.parametrize("fault", ["read", "prepare"])
def test_when_no_form_works_for_days_it_is_said_beside_what_waits(daily, fault):
    """Though fewer than three a day are new to it."""
    daily.role(1)
    daily.run()
    told = []
    for day in range(6):
        for n in (2 * day + 2, 2 * day + 3):
            daily.role(n, None, **{fault: NOT_THERE})
        told.append(("couldn't be filled in today" in daily.run()[0], daily.code))
    assert told == [(False, 0)] * 2 + [(True, 1)] * 4


def test_forms_that_failed_before_do_not_end_the_day_for_a_new_one(daily, monkeypatch):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    for n in (1, 2, 3):
        daily.role(n, None, read=NOT_THERE)
    daily.run()
    daily.run()                                  # they sit this one out
    daily.role(4)
    daily.run()
    assert [len(daily.forms[f"greenhouse-{n}"].runs) for n in (1, 2, 3)] == [2, 2, 2] and daily.app(4)["state"] == READY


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


def test_a_packet_at_a_known_form_is_asked_about_until_it_closes(daily, monkeypatch):
    """Its own link is the form, and nothing else would say so."""
    daily.role(1, None, read={"outcome": "not_sent", "why": "login"})
    daily.run()
    asked = []

    def look(co, jobs, *, owner):
        asked.append([j.company for j in jobs])
        for job in jobs:
            employer_posting._save(co, job, employer_posting.Posting(
                employer_posting.CLOSED, checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    monkeypatch.setattr(packets, "_look_up", look)
    assert daily.by_hand() == ["Co 1"]
    daily.run()
    assert asked == [["Co 1"]] and daily.by_hand() == []


def test_so_is_one_left_to_them_that_the_packets_had_no_room_for(daily, monkeypatch):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    daily.role(1, url="https://careers.example/1")
    form = daily.role(2, None, NAME, RESUME, WORKED)
    daily.run(limit=1)
    _answer(daily, 2, WORKED["label"], "No")
    form.on_prepare = {"outcome": "not_sent", "why": "login"}
    daily.run(limit=1)

    def tag():
        application_card.flag(daily.co, rows := state_sync.board_rows(daily.desk.tracker))
        return rows[1]["application"], application_card.card(daily.co, daily.row(2))["listed"]
    assert tag() == ("by hand", True)

    def look(co, jobs, *, owner):
        for job in jobs:
            employer_posting._save(co, job, employer_posting.Posting(
                employer_posting.CLOSED, checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    monkeypatch.setattr(packets, "_look_up", look)
    daily.run(limit=1)
    assert tag() == ("", False)


@pytest.fixture
def abroad(daily, monkeypatch):
    """`abroad.found` says what the employers' own pages are found to say, by role, when
    today's run asks; `log` is the run's line in the server's log."""
    daily.desk.settings.write_text(ON.replace("'Dallas, TX'", "'Dallas, TX', country_indeed: USA"), encoding="utf-8")
    d = SimpleNamespace(found={}, asked=[])

    def look(co, jobs, *, owner=False, **_):
        d.asked.append([j.company for j in jobs])
        for job in jobs:
            if job.company in d.found:
                employer_posting._save(co, job, employer_posting.Posting(
                    employer_posting.CONFIRMED, url=_form(job.company.split()[-1]), place=d.found[job.company],
                    checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    monkeypatch.setattr(packets, "_look_up", look)
    d.look = look
    return d


def test_a_role_in_another_country_gets_neither_a_form_nor_a_kit(daily, abroad):
    abroad.found = {"Co 1": "Bangalore, India", "Co 2": "Remote, US"}
    abroad_form = daily.role(1, url="https://www.linkedin.com/jobs/view/4000000001")
    daily.role(2, url="https://www.linkedin.com/jobs/view/4000000002")
    daily.run()
    assert abroad_form.modes() == [] and daily.built == ["Co 2"] and daily.app(2)["state"] == READY and daily.by_hand() == []


def test_one_got_ready_before_that_was_known_makes_room(daily, abroad, capsys):
    daily.desk.settings.write_text(daily.desk.settings.read_text(encoding="utf-8") + "  per_day: 1\n", encoding="utf-8")
    daily.role(1, "Globex")
    daily.run()
    daily.role(2, "Acme")
    assert daily.app(1)["state"] == READY
    daily.run()
    assert "greenhouse-2" not in applications.names() and "outside" not in capsys.readouterr().out
    employer_posting._save(daily.co, apply_form.job_for_row(daily.row(1)), employer_posting.Posting(
        employer_posting.CONFIRMED, url=_form(1), place="Bangalore, India", checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    said = daily.run()
    assert daily.app(1)["state"] == daily.app(2)["state"] == READY
    assert said[0].startswith("1 application is waiting for you.") and "1 outside the places searched, 0 failed" in capsys.readouterr().out


def test_nor_does_it_keep_the_same_job_at_home_out(daily, abroad):
    daily.role(1, "Globex")
    daily.run()
    employer_posting._save(daily.co, apply_form.job_for_row(daily.row(1)), employer_posting.Posting(
        employer_posting.CONFIRMED, url=_form(1), place="Remote, Canada", checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    daily.role(2, "GLOBEX")                      # the same employer and title, and a kit of its own here
    daily.run()
    assert daily.app(2)["state"] == READY


@pytest.mark.parametrize("touched", ["approved", "started"])
def test_one_they_had_a_hand_in_still_counts(daily, abroad, touched, capsys):
    daily.role(1, "Globex")
    daily.run()
    if touched == "approved":
        _approve(daily, 1)
    else:
        applications.save({**daily.app(1), "theirs": True}, READY)
    employer_posting._save(daily.co, apply_form.job_for_row(daily.row(1)), employer_posting.Posting(
        employer_posting.CONFIRMED, url=_form(1), place="Remote, Canada", checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    capsys.readouterr()
    daily.run()
    assert f"{int(touched == 'started')} applications waiting" in (out := capsys.readouterr().out) and "outside" not in out


def _found_abroad(daily, n):
    employer_posting._save(daily.co, apply_form.job_for_row(daily.row(n)), employer_posting.Posting(
        employer_posting.CONFIRMED, url=_form(n), place="Remote, Canada", checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))


def test_its_other_row_may_take_the_form_over(daily, abroad):
    """The same opening found on another board, where its evaluation names a place at home."""
    daily.role(1, "Globex")
    daily.run()
    _found_abroad(daily, 1)
    daily.role(2, "Globex Inc.", url="https://www.linkedin.com/jobs/view/4000000002 — Work location: On-site Dallas, TX")
    employer_posting._save(daily.co, apply_form.job_for_row(daily.row(2)), dataclasses.replace(
        employer_posting.saved(daily.co, apply_form.job_for_row(daily.row(1)))))
    daily.run()
    app = daily.app(1)
    assert (app["num"], app["company"], app["state"]) == ("2", "Globex Inc.", READY)


def test_not_once_they_skipped_the_job(daily, abroad):
    daily.role(1, "Globex")
    daily.run()
    _found_abroad(daily, 1)
    daily.role(1, "Globex", status="SKIP")
    daily.role(2, "Globex Inc.", url="https://www.linkedin.com/jobs/view/4000000002 \u2014 Work location: On-site Dallas, TX")
    employer_posting._save(daily.co, apply_form.job_for_row(daily.row(2)), employer_posting.Posting(
        employer_posting.CONFIRMED, url=_form(1), checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    built = list(daily.built)
    assert daily.run() == [] and daily.built == built and daily.app(1)["num"] == "1" and daily.by_hand() == []


def test_one_found_to_be_abroad_while_its_kit_is_built_again_does_not_wait(daily, abroad, monkeypatch, capsys):
    daily.role(1, "Globex")
    daily.run()
    applications.save(daily.app(1), OPEN)
    build = apply_kit.build

    def built(co, root, row, **how):
        _found_abroad(daily, 1)
        return build(co, root, row, **how)
    monkeypatch.setattr(apply_kit, "build", built)
    monkeypatch.setattr(apply_kit, "would_spend", lambda *a, **k: True)
    capsys.readouterr()
    daily.run()
    out = capsys.readouterr().out
    assert "0 applications waiting" in out and "1 outside the places searched" in out


def test_one_found_to_be_abroad_while_its_kit_is_built_is_no_packet(daily, abroad, monkeypatch):
    """Building one asks the employer, where the run hadn't."""
    daily.role(1, "Globex", url="https://careers.example/1")
    daily.role(2, "Acme", url="https://careers.example/2")
    build = apply_kit.build

    def built(co, root, row, **how):
        abroad.found = {"Globex": "Remote, Canada"}
        abroad.look(co, [apply_form.job_for_row(row)])
        return build(co, root, row, **how)
    monkeypatch.setattr(apply_kit, "build", built)
    daily.run()
    assert daily.by_hand() == ["Acme"]
    assert json.loads((daily.co / packets.PACKETS_JSON).read_text(encoding="utf-8"))["ready"] == [
        kit_files.kit_key("https://careers.example/2", "Data Engineer")]


def test_a_packet_from_before_leaves_the_list_as_soon_as_it_is_known(daily, abroad):
    daily.role(1, "Globex", url="https://careers.example/1")
    daily.run()
    assert daily.by_hand() == ["Globex"]
    employer_posting._save(daily.co, apply_form.job_for_row(daily.row(1)), employer_posting.Posting(
        employer_posting.CONFIRMED, url="https://careers.example/1", place="Remote, Canada", checked="2026-12-01T00:00:00+00:00"))
    assert daily.by_hand() == []


def test_every_role_has_its_turn_at_being_looked_up(daily, monkeypatch):
    """Not the same few best ones for good: never asked first, and an answer that couldn't
    be kept counts as having been asked."""
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    monkeypatch.setattr(packets, "MOST_LOOKUPS", 2)
    for n in range(1, 6):
        daily.role(n, url=f"https://www.linkedin.com/jobs/view/400000000{n}")
    daily.role(6)                                # its own link is the form
    daily.role(7, url="https://www.linkedin.com/jobs/view/4000000007")            # the cloud's daily has just asked
    employer_posting._save(daily.co, apply_form.job_for_row(daily.row(7)), employer_posting.Posting(
        employer_posting.NOT_FOUND, checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    looked, clock = [], iter(range(10, 60))

    def look(co, jobs, *, owner):
        looked.append([j.company for j in jobs])
        for job in jobs:
            if job.company in ("Co 1", "Co 4"):
                employer_posting._save(co, job, employer_posting.Posting(
                    employer_posting.NOT_FOUND, checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    monkeypatch.setattr(packets, "_look_up", look)
    monkeypatch.setattr(packets, "_utc", lambda: f"2026-12-01T00:00:{next(clock)}+00:00")
    for _ in range(4):
        daily.run(limit=1)
    waiting = ["Co 6"]                           # under way, so it is asked about every day
    assert looked == [["Co 1", "Co 2"], [*waiting, "Co 3", "Co 4"], [*waiting, "Co 5", "Co 2"], [*waiting, "Co 3", "Co 2"]]


def test_those_with_no_place_to_wait_are_not_looked_up_without_end(daily, monkeypatch):
    """With Auto on, any number of them may be left for later. A day has places for as many as it has forms."""
    daily.desk.settings.write_text(ON + "  per_day: 2\n", encoding="utf-8")
    applications.set_auto({"on": True})
    asked = []
    monkeypatch.setattr(packets, "_look_up", lambda co, jobs, *, owner: asked.append(len(jobs)))
    for day in range(5):
        for n in range(3):
            daily.role(3 * day + n + 1, None, NAME, RESUME, WORKED)
        daily.run(limit=1)
    parked = sum(bool(app.get("parked")) for app in applications.everything())
    assert parked > 4 and max(asked) == 2 + 2 + 1          # those that wait, as many of the parked, and the packet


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
    monkeypatch.setattr(packets, "MOST_LOOKUPS", 1)
    daily.role(1)
    for n in (2, 3):
        daily.role(n, url=f"https://www.linkedin.com/jobs/view/400000000{n}")
    daily.run()
    daily.run()
    assert sorted(asked[0] + asked[1]) == ["Co 1", "Co 2", "Co 3"] and asked[1][0] == "Co 1"
    assert daily.app(1)["state"] == READY and len(daily.by_hand()) == 2
    assert "Globex" not in "".join(capsys.readouterr())


# ── how many wait at once ────────────────────────────────────────────────────

@pytest.mark.parametrize("asked,config,waiting", [({}, "", 5), ({"limit": 3}, "", 3), ({"limit": 8}, "", 7), ({"limit": None}, "", 7),
                                                  ({"min_score": 4.0}, "", 5), ({"limit": None}, "  per_day: 2\n", 2)])
def test_as_many_wait_as_they_want_kept_ready(daily, asked, config, waiting):
    """What the search config says is the most stays the most."""
    daily.desk.settings.write_text(ON + config, encoding="utf-8")
    packets.set_settings(asked)
    for n in range(1, 8):
        daily.role(n)
    daily.run(limit=packets.settings()["limit"] or packets.NO_LIMIT)
    assert sum(app["state"] == READY for app in applications.everything()) == waiting and daily.sent() == 0
    assert len(daily.by_hand()) == min(7 - waiting, asked.get("limit", 5) or 7)


def test_many_new_ones_do_not_mean_as_many_messages(daily):
    """The best few get one of their own; the day's message counts the rest, which is all that is said of them."""
    packets.set_settings({"limit": None})
    for n in range(1, 9):
        daily.role(n)
    daily.discord = 500
    assert len(daily.run()) == 1 + packets.OWN_MESSAGES
    assert not any(applications.told(app["id"]) for app in applications.everything())
    daily.discord = 204
    said = daily.run()
    assert said[0].startswith("8 applications are waiting for you.") and len(said) == 1 + packets.OWN_MESSAGES
    assert all(applications.told(app["id"]) == notices.WAITING for app in applications.everything())
    daily.role(9)
    said = daily.run()
    assert said[1:] == [f"{notices.FILLED_IN}\n{_link(daily.app(9))}"]


def test_one_that_did_not_go_is_said_however_many_wait(daily):
    packets.set_settings({"limit": None})
    for n in range(1, 9):
        daily.role(n)
    daily.discord = 500
    daily.run()
    daily.discord = 204
    last = list(daily.rows)[-1]
    applications.withdraw(_approve(daily, last), "It has changed.")
    said = daily.run()
    assert sum(text.startswith("An application wasn't sent") for text in said) == 1 and len(said) == 2 + packets.OWN_MESSAGES


def test_no_form_is_opened_once_time_is_up(daily, monkeypatch):
    forms = [daily.role(n) for n in (1, 2)]
    monkeypatch.setattr(packets, "RUN_FOR", -1)
    said = daily.run()
    assert not daily.built and not any(form.runs for form in forms)
    assert said == [f"There wasn't time today for all of them. The next run carries on.\n{BOARD}/#ready"] and daily.code == 0
    monkeypatch.setattr(packets, "RUN_FOR", 3600)
    daily.run()
    monkeypatch.setattr(packets, "RUN_FOR", -1)
    os.utime(daily.desk.tmp / "handoff" / "PROFILE.md")          # a new résumé, and no time to fill them in again
    daily.current.clear()
    opened = [len(form.runs) for form in forms]
    said = daily.run()[0]
    assert said.startswith("2 applications are waiting for you.") and "The next run carries on." in said
    assert [len(form.runs) for form in forms] == opened
    monkeypatch.setattr(packets, "RUN_FOR", 3600)
    daily.run()
    monkeypatch.setattr(packets, "RUN_FOR", -1)
    assert "carries on" not in daily.run()[0]    # there was nothing left to do


def test_forms_there_was_no_time_for_are_said_though_the_packets_are_full(daily, monkeypatch):
    daily.role(1, url="https://careers.example/1")
    forms, build = [daily.role(n) for n in (2, 3)], apply_kit.build

    def slowly(*args, **how):
        monkeypatch.setattr(packets, "RUN_FOR", -1)
        return build(*args, **how)
    monkeypatch.setattr(apply_kit, "build", slowly)
    [said] = daily.run(limit=1)
    assert said.startswith("1 role is ready to apply to by hand.\nThere wasn't time today for all of them.")
    assert not any(form.runs for form in forms) and daily.code == 0
    monkeypatch.setattr(packets, "RUN_FOR", 3600)
    monkeypatch.setattr(apply_kit, "build", build)
    assert "carries on" not in daily.run(limit=1)[0] and all(form.runs for form in forms)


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
    daily.run()                                  # a day of rest
    daily.run()
    assert daily.app(1)["state"] == READY and daily.by_hand() == []


def test_one_that_never_fills_in_stays_a_packet_and_takes_no_others_place(daily):
    """It is tried on fewer and fewer days: the first, the third, the sixth."""
    daily.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    form, tries = daily.role(1, None, prepare=NOT_THERE), []
    daily.role(2)
    for _ in range(7):
        daily.run()
        tries.append(form.modes().count("prepare"))
        assert daily.app(2)["state"] == READY and daily.by_hand() == ["Co 1"]
    assert tries == [1, 1, 2, 2, 2, 3, 3] and sorted(daily.built) == ["Co 1", "Co 2"]


@pytest.mark.parametrize("fault", ["read", "prepare"])
def test_forms_that_never_work_do_not_keep_the_others_out(daily, monkeypatch, fault):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    for n in range(1, 4):
        daily.role(n, None, **{fault: NOT_THERE})
    for n in range(4, 7):
        daily.role(n)
    assert "couldn't be filled in" in daily.run()[0]
    said = daily.run()
    assert [daily.app(n)["state"] for n in range(4, 7)] == [READY] * 3 and "couldn't be filled in" not in said[0]
    assert set(daily.by_hand()) >= {"Co 1", "Co 2", "Co 3"}


@pytest.mark.parametrize("other", ["waits", "login"])
def test_but_not_beside_one_that_waits_or_was_opened(daily, monkeypatch, other):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    daily.role(1, None, read=NOT_THERE)
    if other == "waits":
        daily.role(2)
    daily.run()
    if other == "login":
        daily.role(2, None, read={"outcome": "not_sent", "why": "login"})
    assert "couldn't be filled in" not in daily.run()[0]


def test_a_day_on_which_every_form_sits_out_says_so(daily):
    daily.role(1, None, prepare=NOT_THERE)
    said = [daily.run()[0] for _ in range(4)]
    assert ["couldn't be filled in today" in text for text in said] == [True, False, True, False]
    assert ["couldn't be filled in lately, so none was tried today" in text for text in said] == [False, True, False, True]


def test_unless_its_role_is_done(daily):
    daily.role(1, None, prepare=NOT_THERE)
    daily.role(2, url="https://careers.example/2")
    daily.run()
    daily.role(1, status="Applied")
    assert "lately" not in daily.run()[0]


def test_a_form_that_keeps_failing_is_never_given_up_for_good(daily):
    form, tries = daily.role(1, None, prepare=NOT_THERE), []
    for _ in range(20):
        daily.run()
        tries.append(form.modes().count("prepare"))
    assert tries[-1] - tries[-1 - 2 * (packets.LONGEST_REST + 1)] == 2


@pytest.mark.parametrize("fault", [form_runner.WHY["browser"] + apply_form._NO_BROWSER, "no answer"])
def test_a_fault_of_the_computer_is_not_held_against_the_forms(daily, monkeypatch, fault):
    """It is said every day, no more forms are tried that day, and all of them the day it is put right."""
    forms = [daily.role(n) for n in range(1, 4)]
    run, tried = apply_form._run, []

    def no(app, mode, **job):
        tried.append(app["id"])
        raise apply_form._no_answer() if fault == "no answer" else Refused(fault)
    monkeypatch.setattr(apply_form, "_run", no)
    for day in range(1, 4):
        assert "Forms couldn't be filled in today." in daily.run()[0] and len(tried) == day and daily.code == 1
    monkeypatch.setattr(apply_form, "_run", run)
    daily.run()
    assert [form.modes() for form in forms] == [["read", "prepare"]] * 3


@pytest.mark.parametrize("filled", [0, 1])
def test_the_switch_thrown_while_it_runs_is_no_failure(daily, monkeypatch, filled):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    for n in range(1, 4):
        daily.role(n)
    build = apply_kit.build

    def stopped(co, root, row, **how):
        if row["company"] == f"Co {filled + 1}":
            applications.stop()
        return build(co, root, row, **how)
    monkeypatch.setattr(apply_kit, "build", stopped)
    [text] = daily.run()
    assert text.startswith(f"Applications are stopped, so no {'more ' if filled else ''}forms were filled in.\n")
    assert "couldn't" not in text
    monkeypatch.setattr(apply_kit, "build", build)
    applications.resume()
    for n in range(1, 4):
        daily.later(f"greenhouse-{n}", packets.CUT_SHORT + 60) if daily.app(n) else None
    assert len(daily.run()) == 4 and [daily.app(n)["state"] for n in range(1, 4)] == [READY] * 3


@pytest.mark.parametrize("filled", [True, False])
def test_ones_that_only_wait_say_nothing_of_the_form_filler(daily, monkeypatch, filled):
    """Two stand between three that fail. Only when they are filled in now does it work."""
    monkeypatch.setattr(packets, "_in_hand", lambda *a, hand=packets._in_hand: sorted(hand(*a), key=lambda pair: int(pair[0]["num"])))
    forms = [daily.role(n) for n in range(1, 6)]
    daily.run()
    for n in (1, 3, 5):
        applications.save(daily.app(n), OPEN)
        forms[n - 1].on_prepare = NOT_THERE
    if filled:
        for n in (2, 4):
            applications.save(daily.app(n), OPEN)
    assert ("Forms couldn't be filled in today." in daily.run()[0]) is not filled


def test_a_form_that_opens_and_then_needs_answers_shows_that_the_form_filler_works(daily, monkeypatch):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    for n in range(1, 6):
        daily.role(n, None, NAME, RESUME, WORKED, **({} if n == 3 else {"read": NOT_THERE}))
    assert "couldn't be filled in" not in daily.run()[0]
    assert daily.app(3)["state"] == OPEN and all(len(daily.forms[f"greenhouse-{n}"].runs) == 1 for n in range(1, 6))


def test_two_that_fail_are_said_too(daily):
    """Fewer than it takes to give up for the day, and still nobody has a form to look at."""
    for n in (1, 2):
        daily.role(n, None, prepare=NOT_THERE)
    assert "\nForms couldn't be filled in today." in "\n" + daily.run()[0]


def test_one_failure_beside_what_waits_is_not_worth_a_line(daily, monkeypatch):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    daily.role(1)
    daily.role(2, None, read=NOT_THERE)
    assert "couldn't be filled in" not in daily.run()[0]


def test_a_link_that_leads_to_no_form_is_no_failure_of_the_form_filler(daily, monkeypatch):
    """It names a Greenhouse job, and nobody can tell whose."""
    monkeypatch.setattr(form_answers, "form_address", lambda links, company: "")
    daily.role(1, url="https://careers.example/jobs?gh_jid=1")
    said = daily.run()
    assert daily.by_hand() == ["Co 1"] and "couldn't be filled in" not in said[0]


def test_a_day_that_filled_in_some_says_some(daily, monkeypatch):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    daily.role(1)
    for n in range(2, 5):
        daily.role(n, None, read=NOT_THERE)
    said = daily.run()
    assert said[0].startswith("1 application is waiting for you.\nSome forms couldn't be filled in today.")


def test_one_whose_posting_closed_no_longer_waits_and_makes_room(daily, monkeypatch):
    daily.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    daily.role(1)
    daily.run()
    daily.role(2)
    monkeypatch.setattr(apply_kit, "_employer", lambda co, job: {"closed": job.company == "Co 1"})
    looked = []
    monkeypatch.setattr(packets.screen, "classify_liveness_each", lambda jobs, url_of, **k: looked.extend(jobs) or iter(()))
    said = daily.run()
    assert daily.app(2)["state"] == READY and said[0].startswith("1 application is waiting for you.\n") and daily.by_hand() == []


def test_a_closed_one_is_looked_at_and_counted_once(daily, monkeypatch, capsys):
    daily.role(1, None, NAME, RESUME, WORKED)
    daily.run()
    looked = []
    monkeypatch.setattr(packets, "_closed", lambda co, job: looked.append(job.company) or True)
    capsys.readouterr()
    daily.run()
    assert looked == ["Co 1"] and " 1 closed" in capsys.readouterr().out


@pytest.mark.parametrize("off", ["setting", "switch", "missing"])
def test_one_cut_short_is_a_packet_while_no_form_can_be_filled_in(daily, monkeypatch, off):
    daily.role(1)
    daily.broken.add("Co 1")
    daily.run()
    daily.broken.clear()
    daily.later("greenhouse-1", packets.CUT_SHORT + 60)
    if off == "setting":
        daily.desk.settings.write_text(ON.replace("prepare: true", "prepare: false"), encoding="utf-8")
    elif off == "switch":
        applications.stop()
    else:
        monkeypatch.setattr(features, "application_gaps", lambda *a, **k: [features.Gap("x", "you", "It isn't installed.")])
    daily.run()
    assert daily.by_hand() == ["Co 1"]


def test_one_the_board_has_just_opened_is_left_to_it(daily):
    """Its kit is being built there now."""
    daily.role(1)
    apply_form.read_form(daily.co, daily.row(1))
    daily.run()
    assert daily.built == [] and daily.app(1)["state"] == OPEN and daily.by_hand() == []


def test_a_kit_that_cannot_be_built_is_paid_for_once_a_day_and_takes_no_place(daily):
    daily.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    daily.role(1)
    daily.broken.add("Co 1")
    daily.run()
    daily.later("greenhouse-1", packets.CUT_SHORT + 60)
    daily.role(2)
    daily.built.clear()
    daily.run()
    assert sorted(daily.built) == ["Co 1", "Co 2"] and daily.app(2)["state"] == READY


def test_one_the_page_turns_away_at_the_last_step_is_a_packet_the_same_day(daily):
    form = daily.role(1, None, NAME, RESUME, WORKED)
    daily.run()
    _answer(daily, 1, WORKED["label"], "No")
    form.on_prepare = {"outcome": "not_sent", "why": "login"}
    said = daily.run()
    assert daily.app(1)["state"] == BY_HAND and daily.by_hand() == ["Co 1"] and "application" not in said[0]


def test_also_when_there_are_packets_enough(daily, monkeypatch):
    """It was theirs to answer yesterday, and must not drop off the list without a word."""
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    daily.role(1, url="https://careers.example/1")
    form = daily.role(2, None, NAME, RESUME, WORKED)
    daily.run(limit=1)
    _answer(daily, 2, WORKED["label"], "No")
    form.on_prepare = {"outcome": "not_sent", "why": "login"}
    for _ in range(2):
        daily.run(limit=1)
        application_card.flag(daily.co, rows := state_sync.board_rows(daily.desk.tracker))
        assert daily.by_hand() == ["Co 1"] and [r["application"] for r in rows] == ["", "by hand"]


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


def test_a_form_ruled_out_for_want_of_a_resume_is_opened_once_there_is_one(daily, monkeypatch):
    """A Markdown résumé, and LibreOffice installed a day later."""
    form, files = daily.role(1), apply_form._kit_files
    monkeypatch.setattr(apply_form, "_kit_files", lambda *a, **k: iter(()))
    for _ in range(2):
        daily.run()
    assert daily.app(1)["state"] == BY_HAND and "Resume" in daily.app(1)["why"] and form.modes() == ["read"]
    monkeypatch.setattr(apply_form, "_kit_files", files)
    daily.run()
    assert daily.app(1)["state"] == READY


def test_a_kit_that_cannot_be_rebuilt_leaves_the_application_as_it_was(daily):
    daily.role(1)
    daily.run()
    before = daily.app(1)
    daily.current.clear()
    daily.broken.add("Co 1")
    daily.run()
    assert daily.app(1) == before and daily.code == 0


def test_and_it_is_not_said_to_be_missing(daily):
    daily.role(1)
    daily.run()
    daily.current.clear()
    daily.broken.add("Co 1")
    assert daily.run() == [f"1 application is waiting for you.\n{BOARD}/#ready"]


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

def test_a_setting_changed_since_brings_the_form_back(daily, monkeypatch):
    daily.desk.settings.write_text(ON.replace("hidden_check: send", "hidden_check: stop"), encoding="utf-8")
    form = daily.role(1)
    said = daily.run()
    assert daily.app(1)["state"] == BY_HAND and daily.by_hand() == ["Co 1"]
    assert "The forms opened today check for bots out of sight" in said[0] and "hidden_check" in said[0]
    monkeypatch.setenv("UI_REMOTE_OWNER", "pat")
    theirs = packets.message(packets.Day(forms=5, read=2, barred=2))
    assert "out of sight" in theirs and "ask whoever runs this server" in theirs and "hidden_check" not in theirs
    monkeypatch.delenv("UI_REMOTE_OWNER")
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


def test_the_same_posting_on_the_employers_own_site_that_was_applied_to_by_hand(daily):
    form = daily.role(1, "Acme")
    daily.rows[2] = ("Acme", "Data Engineer, Platform", "https://careers.acme.example/jobs?gh_jid=1", "Applied")
    daily.write()
    daily.run()
    assert daily.by_hand() == [] and form.runs == [] and applications.names() == []


def test_two_rows_of_one_form_that_wants_a_login_are_one_packet(daily):
    form = daily.role(1, "Acme", read={"outcome": "not_sent", "why": "login"})
    daily.rows[2] = ("Acme", "Data Engineer, Platform", _form(1) + "?gh_src=x", "Evaluated")
    daily.write()
    daily.run()
    assert daily.by_hand() == ["Acme"] and form.modes() == ["read"]


@pytest.mark.parametrize("known", ["ask", "closed"])
def test_what_only_the_kit_finds_out_still_counts(daily, monkeypatch, known):
    """The description comes with it, and the employer's own posting."""
    monkeypatch.setattr(apply_kit, "_ask_first", lambda co, job: "A recruiter." if known == "ask" and daily.built else "")
    monkeypatch.setattr(apply_kit, "_employer", lambda co, job: {"closed": known == "closed" and bool(daily.built)})
    daily.role(1, url="https://careers.example/1")
    said = daily.run()
    assert daily.built == ["Co 1"] and daily.by_hand() == [] and ("decision" in "".join(said)) is (known == "ask")


@pytest.mark.parametrize("state", [READY, APPROVED, SENDING, UNCONFIRMED, APPLIED])
def test_one_taken_on_at_the_board_while_the_day_runs_is_no_packet(daily, monkeypatch, state):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    daily.role(1, url="https://careers.example/1")
    daily.role(2)
    build = apply_kit.build

    def meanwhile(co, root, row, **how):
        if row["company"] == "Co 1":
            applications.save(apply_form.prepare(co, daily.row(2)), state)
        return build(co, root, row, **how)
    monkeypatch.setattr(apply_kit, "build", meanwhile)
    said = daily.run()
    assert daily.by_hand() == ["Co 1"] and said[0].startswith("1 role is ready to apply to by hand.")


def test_one_approved_while_the_day_was_filling_it_in_is_no_packet(daily, monkeypatch):
    daily.role(1)
    with_kit = apply_form.with_kit

    def meanwhile(co, row, app, **how):
        monkeypatch.setattr(apply_form, "with_kit", with_kit)
        apply_form.prepare(co, row)
        _approve(daily, 1)
        return with_kit(co, row, app, **how)
    monkeypatch.setattr(apply_form, "with_kit", meanwhile)
    daily.run()
    assert daily.app(1)["state"] == APPROVED and daily.by_hand() == []


def test_a_role_the_board_cannot_open_stays_a_packet(daily):
    """Added by hand, with no report: nobody could look its form over."""
    form = daily.role(1)
    tracker = daily.desk.tracker
    tracker.write_text(tracker.read_text(encoding="utf-8").replace("[1](reports/1-x.md)", "-"), encoding="utf-8")
    daily.run()
    assert form.runs == [] and daily.by_hand() == ["Co 1"]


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
    daily.rows[3] = ("Acme", "Data Engineer, Infrastructure", "https://careers.acme.example/jobs?gh_jid=1", "Evaluated")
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
    assert [r["role"] for r in rows if r["packet"]] == ["Data Engineer"] and form.modes() == ["read", "prepare"]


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
    assert applications.names() == [] and daily.code == 1       # so whoever runs the timer hears of it


def test_a_record_nobody_can_read_stops_the_forms_and_not_the_day(daily):
    daily.role(1)
    daily.run()
    (applications.folder("greenhouse-1") / applications.RECORD).write_text("{", encoding="utf-8")
    form = daily.role(2)
    said = daily.run()
    assert form.runs == [] and daily.by_hand() == ["Co 2"]        # and nothing for the one that may have been sent
    assert "Forms couldn't be filled in today." in said[0] and daily.code == 1


def test_a_record_that_cannot_be_opened_is_no_reason_for_no_packets(daily):
    """One another account left behind, say, and no form is asked for."""
    daily.role(1)
    daily.run()
    daily.desk.settings.write_text(ON.replace("prepare: true", "prepare: false"), encoding="utf-8")
    at = applications.folder("greenhouse-1") / applications.RECORD
    at.unlink()
    at.mkdir()
    daily.role(2)
    daily.run()
    assert daily.by_hand() == ["Co 2"] and daily.code == 0


@pytest.mark.parametrize("cut_off", [True, False])
def test_nor_does_one_that_cannot_be_written(daily, monkeypatch, cut_off):
    """Two were cut off while they were sent, or before, and the first can't be put right."""
    for n in (1, 2):
        daily.role(n)
    daily.run()
    for n in (1, 2):
        app = _approve(daily, n)
        if cut_off:
            applications.begin(app, 5)
        else:
            daily.later(app["id"], applications.LONGEST_WAIT + form_runner.MAX_SECONDS + 60)
    write = applications._write

    def locked(path, value):
        if path.parent.name == "greenhouse-1":
            raise PermissionError(13, "Permission denied")
        write(path, value)
    monkeypatch.setattr(applications, "_write", locked)
    said = daily.run()
    assert [daily.app(n)["state"] for n in (1, 2)] == ([SENDING, UNCONFIRMED] if cut_off else [APPROVED, READY])
    assert said[1:] == [f"{notices.AFTER_A_YES[UNCONFIRMED] if cut_off else notices.NOT_SENT}\n{_link(daily.app(2))}"]


@pytest.mark.parametrize("on", [True, False])
def test_nor_does_it_hide_how_the_others_ended(daily, on):
    for n in (1, 2, 3):
        daily.role(n)
    daily.run()
    applications.begin(_approve(daily, 2), 5)
    _approve(daily, 3)
    (applications.folder("greenhouse-1") / applications.RECORD).write_text("{", encoding="utf-8")
    daily.later("greenhouse-3", applications.LONGEST_WAIT + form_runner.MAX_SECONDS + 60)
    if not on:
        daily.desk.settings.write_text(ON.replace("prepare: true", "prepare: false"), encoding="utf-8")
    said = daily.run()
    assert daily.app(2)["state"] == UNCONFIRMED and daily.app(3)["why"] == applications.LOST
    assert {line.split("\n")[0] for line in said if "?application=" in line} == {notices.AFTER_A_YES[UNCONFIRMED], notices.NOT_SENT}


def test_a_folder_it_cannot_write_to_costs_the_forms_and_not_the_day(daily, monkeypatch, capfd):
    def full(*a, **k):
        raise PermissionError(13, "Permission denied", "/home/pat/output/applications/greenhouse-1")
    monkeypatch.setattr(applications, "settle", full)
    daily.role(1)
    [text] = daily.run()
    assert "Forms couldn't be filled in today." in text and daily.by_hand() == ["Co 1"]
    monkeypatch.setattr(packets, "gather", full)
    [text] = daily.run()
    assert "New ones couldn't be prepared today." in text and daily.code == 1
    assert "pat" not in "".join(capfd.readouterr())
    assert "greenhouse-1" in (daily.co / packets.PACKETS_LOG).read_text(encoding="utf-8")


@pytest.mark.parametrize("settings", [ON + "  per_day: [\n", ON.replace("[Initech]", "{Initech: yes}")])
def test_nothing_is_prepared_by_settings_nobody_can_read(daily, settings):
    """They hold the never-apply list. What was ready stays."""
    daily.role(1, url="https://careers.example/1")
    daily.run()
    daily.desk.settings.write_text(settings, encoding="utf-8")
    daily.role(2, "Initech", url="https://careers.example/2")
    [text] = daily.run()
    assert text == "Your search settings can't be read, so nothing was got ready today. The log says why.\nhttps://board.example/#ready"
    assert daily.built == ["Co 1"] and daily.by_hand() == ["Co 1"] and daily.code == 1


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


@pytest.mark.parametrize("dead", ["key", "ai"])
def test_a_decision_needs_no_ai(daily, monkeypatch, dead):
    """A recruiter's posting stays on the list, and one whose form is a never-apply employer's stays off it."""
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    daily.role(5, "Globex").form["company"] = "Initech"
    daily.run()
    for n in range(1, 5):
        daily.role(n, url=f"https://careers.example/{n}")
        daily.broken.add(f"Co {n}")
    monkeypatch.setattr(apply_kit, "_ask_first", lambda co, job: "Who is it?" if job.company in ("Co 4", "Globex") else "")
    if dead == "key":
        monkeypatch.setattr(features, "kit_gaps", lambda co, hosted: [features.Gap("provider", "you", "There is no AI key.")])
    assert "1 role needs a decision from you first." in daily.run()[0]


def test_one_kit_that_failed_is_tried_again_in_its_place(daily):
    """A passing fault, and with the packets full the walk would never come back to it."""
    daily.role(1, None, NAME, RESUME, WORKED)
    daily.role(2, url="https://careers.example/2")
    daily.broken.add("Co 1")
    daily.run(limit=1)
    daily.broken.clear()
    daily.later("greenhouse-1", packets.CUT_SHORT + 60)
    assert daily.run(limit=1)[1:] == [f"An application needs an answer from you.\n{_link(daily.app(1))}"]


def test_a_form_filled_in_on_the_board_while_its_kit_was_built_is_no_packet(daily, monkeypatch):
    daily.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    daily.role(1)
    daily.run()
    daily.role(2)
    build = apply_kit.build

    def meanwhile(co, root, row, **how):
        monkeypatch.setattr(apply_kit, "build", build)
        built = build(co, root, row, **how)
        apply_form.prepare(co, row)
        return built
    monkeypatch.setattr(apply_kit, "build", meanwhile)
    daily.run()
    assert daily.app(2)["state"] == READY and daily.by_hand() == []


def test_a_row_that_changes_meanwhile_costs_only_its_own_message(daily, monkeypatch):
    """A Refresh gives it another link while the next role's kit is built."""
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    for n in (1, 2, 3):
        daily.role(n)
    build = apply_kit.build

    def meanwhile(co, root, row, **how):
        if row["company"] == "Co 3":
            daily.role(1, url="https://careers.example/1")
        return build(co, root, row, **how)
    monkeypatch.setattr(apply_kit, "build", meanwhile)
    said = daily.run()
    assert "couldn't" not in said[0] and daily.code == 0
    assert sorted(said[1:]) == sorted(f"{notices.FILLED_IN}\n{_link(daily.app(n))}" for n in (2, 3))


def test_the_switch_is_said_with_no_new_form_to_open(daily):
    daily.role(1)
    daily.run()
    applications.stop()
    assert daily.run()[0].startswith("Applications are stopped, so no forms were filled in.")


def test_a_dead_ai_is_said_beside_what_is_ready(daily):
    daily.role(1, url="https://careers.example/1")
    daily.run()
    for n in range(2, 7):
        daily.role(n, url=f"https://careers.example/{n}")
        daily.broken.add(f"Co {n}")
    [text] = daily.run()
    assert "1 role is ready to apply to by hand, none of them new." in text or "ready to apply" not in text
    assert "New ones couldn't be prepared today. The log says why." in text and daily.code == 1


def test_a_dead_ai_takes_nothing_off_the_list(daily, monkeypatch):
    """Day after day, with applications under way whose kits it never got to build."""
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    for n in (1, 2):
        daily.role(n, url=f"https://careers.example/{n}")
    daily.run()
    for n in range(3, 8):
        daily.role(n)
        daily.broken.add(f"Co {n}")
    for _ in range(3):
        daily.built.clear()
        [text] = daily.run()
        assert daily.by_hand() == ["Co 1", "Co 2"] and len(daily.built) == packets.MAX_FAILURES and daily.code == 1
        assert "2 roles are ready to apply to by hand, none of them new.\nNew ones couldn't be prepared today." in text
        for name in applications.names():
            daily.later(name, packets.CUT_SHORT + 60)
    daily.current.discard(("Co 1", "Data Engineer"))         # out of date now, and still there to apply with
    daily.run()
    assert daily.by_hand() == ["Co 1", "Co 2"]


@pytest.mark.parametrize("down", [("Co 1", "Co 2", "Co 3", "Co 4", "Co 5"), ("Co 1",)])
def test_a_packet_whose_kit_cannot_be_made_again_stays_one(daily, monkeypatch, down):
    """The best ones are tried first, so they are the ones that would be lost."""
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    for n in range(1, 6):
        daily.role(n, url=f"https://careers.example/{n}")
    daily.run()
    daily.broken |= set(down)
    daily.current -= {(name, "Data Engineer") for name in down}
    for _ in range(3):
        daily.run()
        assert daily.by_hand() == [f"Co {n}" for n in range(1, 6)]


def test_a_kit_that_fails_is_paid_for_once_whoever_asks_first(daily):
    """An application that wouldn't fill in is a packet too."""
    daily.role(1, None, prepare=NOT_THERE)
    daily.run()
    daily.run()
    daily.current.clear()
    daily.broken.add("Co 1")
    daily.built.clear()
    daily.run()
    assert daily.built == ["Co 1"] and daily.by_hand() == ["Co 1"]


@pytest.mark.parametrize("dead", ["key", "ai"])
def test_a_packet_becomes_no_application_without_a_kit(daily, monkeypatch, dead):
    """They have just switched it on. With no key its form isn't even opened."""
    daily.desk.settings.write_text(ON.replace("prepare: true", "prepare: false"), encoding="utf-8")
    form = daily.role(1)
    daily.run()
    daily.desk.settings.write_text(ON, encoding="utf-8")
    daily.current.clear()
    daily.broken.add("Co 1")
    if dead == "key":
        monkeypatch.setattr(features, "kit_gaps", lambda co, hosted: [features.Gap("provider", "you", "There is no AI key.")])
    daily.run()
    assert daily.by_hand() == ["Co 1"] and form.modes() == ([] if dead == "key" else ["read"])


def test_with_no_ai_no_posting_is_looked_at_for_nothing(daily, monkeypatch):
    looked = []
    monkeypatch.setattr(packets, "_closed", lambda co, job: looked.append(job.company))
    monkeypatch.setattr(features, "kit_gaps", lambda co, hosted: [features.Gap("provider", "you", "There is no AI key.")])
    for n in range(1, 4):
        daily.role(n, url=f"https://careers.example/{n}")
    daily.run()
    assert looked == []


@pytest.mark.parametrize("why", ["sent", "closed", "never", "recruiter", "waiting"])
@pytest.mark.parametrize("dead", ["key", "ai"])
def test_unless_it_is_no_role_to_apply_to_any_more(daily, monkeypatch, why, dead):
    """As it would be with the AI there."""
    daily.role(1, "Globex", url="https://careers.example/jobs?gh_jid=1", read={"outcome": "not_sent", "why": "login"})
    monkeypatch.setattr(form_answers, "form_address", lambda links, company: _form(1))
    daily.run()
    assert daily.by_hand() == ["Globex"]
    daily.current.clear()
    daily.broken.add("Globex")
    if dead == "key":
        monkeypatch.setattr(features, "kit_gaps", lambda co, hosted: [features.Gap("provider", "you", "There is no AI key.")])
    if why == "sent":
        daily.role(2, "Globex", url=_form(1), status="Applied", title="Data Engineer, Platform")
    elif why == "closed":
        monkeypatch.setattr(packets, "_closed", lambda co, job: True)
    elif why == "never":
        app = daily.app(1)
        applications.save({**app, "about": {"company": "Initech"}})
    elif why == "recruiter":
        monkeypatch.setattr(apply_kit, "_ask_first", lambda co, job: "Who is it?")
    else:
        daily.role(2, "Globex", url=_form(1), title="Data Engineer, Platform")
        applications.save({**daily.app(1), "role": "Data Engineer, Platform", "found": _form(1), "kit": True}, READY)
    daily.run()
    assert daily.by_hand() == []


def test_kits_that_never_come_out_do_not_stop_the_others(daily, monkeypatch):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    for n in range(1, 4):
        daily.role(n, url=f"https://careers.example/{n}")
        daily.broken.add(f"Co {n}")
    for n in range(4, 6):
        daily.role(n, url=f"https://careers.example/{n}")
    daily.run()
    assert daily.by_hand() == [] and daily.built == ["Co 1", "Co 2", "Co 3"]
    daily.built.clear()
    daily.run()
    assert daily.by_hand() == ["Co 4", "Co 5"] and daily.built == ["Co 4", "Co 5", "Co 1", "Co 2", "Co 3"]


def test_nor_do_three_on_the_list_that_cannot_be_made_again(daily, monkeypatch):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    for n in range(1, 4):
        daily.role(n, url=f"https://careers.example/{n}")
    daily.run()
    daily.current.clear()
    daily.broken |= {"Co 1", "Co 2", "Co 3"}
    daily.role(4, url="https://careers.example/4")
    daily.role(5, url="https://careers.example/5")
    daily.run()
    assert daily.by_hand() == ["Co 1", "Co 2", "Co 3"]
    daily.built.clear()
    daily.run(limit=4)
    assert daily.by_hand() == ["Co 1", "Co 2", "Co 3", "Co 4"] and daily.built == ["Co 4"]
    daily.broken.clear()
    daily.run(limit=4)
    assert daily.built == ["Co 4", "Co 1", "Co 2", "Co 3"]


def test_nor_do_applications_whose_kits_never_come_out(daily, monkeypatch):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    for n in range(4, 7):
        daily.role(n)
        daily.broken.add(f"Co {n}")
    daily.run()
    for n in range(1, 4):
        daily.role(n)
        daily.later(f"greenhouse-{n + 3}", packets.CUT_SHORT + 60)
    daily.run()
    assert [daily.app(n)["state"] for n in range(1, 4)] == [READY] * 3


def test_a_missing_key_still_counts_and_announces_what_waits(daily, monkeypatch):
    daily.role(1)
    daily.role(2, None, NAME, RESUME, WORKED)
    daily.role(3, url="https://careers.example/3")
    daily.run(notify=False)
    _answer(daily, 2, WORKED["label"], "No")
    monkeypatch.setattr(features, "kit_gaps", lambda co, hosted: [features.Gap("provider", "you", "There is no AI key.")])
    daily.role(4, url="https://careers.example/4")
    daily.current.discard(("Co 1", "Data Engineer"))         # a kit out of date is no reason to ask a dead AI
    daily.built.clear()
    said = daily.run()
    assert said[0].startswith("2 applications are waiting for you.\n1 role is ready to apply to by hand, none of them new.\n"
                              "New ones couldn't be prepared today.")
    assert [line.split("\n")[0] for line in said[1:]] == [notices.FILLED_IN] * 2 and daily.built == [] and daily.code == 1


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


@pytest.mark.parametrize("lost", [True, False])
def test_it_is_said_even_when_the_form_was_filled_in_again_first(daily, lost):
    """The board couldn't say it, and the daily run has a new résumé or a new form to fill in."""
    form = daily.role(1)
    daily.run()
    app = _approve(daily, 1)
    if lost:
        daily.later("greenhouse-1", applications.LONGEST_WAIT + form_runner.MAX_SECONDS + 60)
        job = apply_form.job_for_row(daily.row(1))
        (kit_files.kit_dir(daily.co, job.url, job.role) / kit_files.RESUME_PDF).write_bytes(b"%PDF another")
    else:
        form.form["seen"] = "v2"
        apply_form.send(daily.co, "greenhouse-1")
    daily.discord = 500                          # nor does Discord take it that day
    daily.run()
    assert daily.app(1)["state"] == READY and daily.app(1)["why"] == ""
    daily.discord = 204
    assert daily.run()[1:] == [f"{notices.NOT_SENT}\n{_link(app)}"]
    assert len(daily.run()) == 1 and application_card.card(daily.co, daily.row(1))["last"]


@pytest.mark.parametrize("cut_off", [True, False])
@pytest.mark.parametrize("gone", [True, False])
def test_it_is_said_even_when_the_role_has_another_link_or_is_gone(daily, cut_off, gone):
    """A Refresh gave it the other job board's, say, and no row is the application's any more."""
    daily.role(1)
    daily.run()
    app = _approve(daily, 1)
    if cut_off:
        applications.begin(app, 5)
    else:
        daily.later("greenhouse-1", applications.LONGEST_WAIT + form_runner.MAX_SECONDS + 60)
    daily.rows[1] = ("Other", "Role", "https://careers.example/1", "Evaluated") if gone else (
        "Co 1", "Data Engineer", "https://www.linkedin.com/jobs/view/4000000001", "Evaluated")
    daily.write()
    text = notices.AFTER_A_YES[UNCONFIRMED] if cut_off else notices.NOT_SENT
    assert [f"{text}\n{_link(app)}" in daily.run() for _ in range(3)] == [True, False, False]


def test_one_that_closed_before_the_form_was_filled_in_again(daily):
    """The board couldn't say that it wasn't sent, and by now there is nothing to do by hand."""
    form = daily.role(1)
    daily.run()
    app = _approve(daily, 1)
    form.form["seen"] = "v2"
    apply_form.send(daily.co, "greenhouse-1")
    form.on_prepare = {"outcome": "not_sent", "why": "closed"}
    assert f"{notices.CLOSED}\n{_link(app)}" in daily.run()
    assert daily.app(1)["state"] == BY_HAND


def test_two_under_way_with_one_title_at_one_employer(daily):
    """Started from the board. Both are waiting, and both are said."""
    for n in (1, 2):
        daily.role(n, "Acme", NAME, RESUME, WORKED)
        apply_form.prepare(daily.co, daily.row(n))
    said = daily.run()
    assert said[0].startswith("2 applications are waiting for you.") and len(said) == 3


def test_a_job_posted_again_is_opened_where_it_is_now(daily):
    """The old one was closed. Its row has a second application from then on, and it is the one that counts."""
    found = "https://www.linkedin.com/jobs/view/4000000001"
    old, new = daily.role(1, url=found, read={"outcome": "not_sent", "why": "closed"}), daily.role(2, "Co 1", NAME, RESUME, WORKED)
    del daily.rows[2]
    daily.write()

    def leads_to(n):
        employer_posting._save(daily.co, apply_form.job_for_row(daily.row(1)), employer_posting.Posting(
            employer_posting.CONFIRMED, url=_form(n), checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    leads_to(1)
    daily.run()
    assert daily.app(1)["why"] == form_runner.WHY["closed"] and daily.by_hand() == []
    leads_to(2)
    assert daily.run()[1:] == [f"An application needs an answer from you.\n{_link(daily.app(2))}"]
    assert daily.run()[0].startswith("1 application is waiting for you.") and (old.modes(), new.modes()) == (["read"], ["read"])


def test_of_two_for_one_role_only_the_newer_counts(daily):
    """They started the second from the card, once the employer had posted the job again."""
    daily.role(1, "Acme", NAME, RESUME, WORKED, url="https://www.linkedin.com/jobs/view/4000000001")
    daily.role(2, "Acme", NAME, RESUME, WORKED)
    del daily.rows[2]
    daily.write()
    for n in (1, 2):
        employer_posting._save(daily.co, apply_form.job_for_row(daily.row(1)), employer_posting.Posting(
            employer_posting.CONFIRMED, url=_form(n), checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
        apply_form.prepare(daily.co, daily.row(1))
    os.utime(applications.folder("greenhouse-1") / applications.RECORD, (1, 1))
    said = daily.run()
    assert said[0].startswith("1 application is waiting for you.") and [_link(daily.app(2)) in line for line in said[1:]] == [True]


def test_one_that_was_sent_is_never_begun_again_at_another_link(daily):
    """The employer's form didn't take it, and the card goes by that one for good."""
    daily.role(1, "Acme", url="https://www.linkedin.com/jobs/view/4000000001",
               ends={"outcome": "not_sent", "why": "refused", "page": "", "picture": ""})
    new = daily.role(2, "Acme")
    del daily.rows[2]
    daily.write()

    def leads_to(n):
        employer_posting._save(daily.co, apply_form.job_for_row(daily.row(1)), employer_posting.Posting(
            employer_posting.CONFIRMED, url=_form(n), checked=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    leads_to(1)
    daily.run()
    _approve(daily, 1)
    apply_form.send(daily.co, "greenhouse-1")
    leads_to(2)
    daily.run()
    assert daily.app(1)["state"] == BY_HAND and new.runs == []


def test_one_that_closed_does_not_come_back_when_its_link_is_lost(daily, monkeypatch):
    daily.role(1, read={"outcome": "not_sent", "why": "closed"})
    daily.run()
    assert daily.app(1)["why"] == form_runner.WHY["closed"]
    monkeypatch.setattr(apply_form, "form_of", lambda co, job: "")
    daily.run()
    assert daily.by_hand() == []


def test_one_taken_back_after_a_message_is_not_announced_again(daily):
    daily.role(1)
    daily.run()
    _approve(daily, 1)
    applications.withdraw(daily.app(1), "It has changed.")
    assert len(daily.run()) == 2
    _approve(daily, 1)
    applications.withdraw(daily.app(1), apply_form.TOOK_BACK)
    assert len(daily.run()) == 1


def test_one_whose_posting_closed_is_not_called_theirs_to_do(daily):
    form = daily.role(1)
    daily.run()
    app = _approve(daily, 1)
    form.ends = {"outcome": "not_sent", "why": "closed", "page": "", "picture": ""}
    apply_form.send(daily.co, "greenhouse-1")
    assert f"{notices.CLOSED}\n{_link(app)}" in daily.run()


def test_one_ruled_out_since_says_so_now(daily):
    app = {"id": "greenhouse-1", "state": BY_HAND, "why": "It asks for a login.", "history": [
        {"state": APPROVED, "at": "1", "why": ""}, {"state": OPEN, "at": "2", "why": "It has changed."},
        {"state": BY_HAND, "at": "3", "why": "It asks for a login."}]}
    assert notices.about(app) == ("open 2", notices.AFTER_A_YES[BY_HAND])
    # An answer they changed themselves took the yes back.
    app["history"][1]["why"] = ""
    assert notices.about(app) == ("", "")


@pytest.mark.parametrize("status,state,said", [
    ("SKIP", READY, 0), ("Applied", READY, 0), ("Evaluated", READY, 1), (None, READY, 1), ("Applied", UNCONFIRMED, 1)])
def test_nothing_is_said_once_they_have_moved_the_role_on(daily, status, state, said):
    """Before its turn came. A role that is gone from the board is why it wasn't sent, and
    one that may have gone is theirs to know of whatever they did meanwhile."""
    daily.role(1)
    daily.run()
    _approve(daily, 1)
    if status:
        daily.role(1, status=status)
    else:
        daily.rows[1] = ("Other", "Role", "https://careers.example/1", "Evaluated")
        daily.write()
    applications.save(daily.app(1), state, "It has changed.")
    sent = []
    daily.said.append(sent)
    notices.tell, tell = (lambda *a, **k: sent.append(a)), notices.tell
    try:
        notices.after_sending(daily.co, "greenhouse-1")
    finally:
        notices.tell = tell
    assert len(sent) == said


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
    notices.after_sending(daily.co, "greenhouse-1")
    assert said == []                            # by their own hand
    app = go()
    applications.stop()
    notices.after_sending(daily.co, "greenhouse-1")
    applications.resume()
    assert said == []                            # and again
    go()
    form.form["seen"] = "v2"
    apply_form.send(daily.co, "greenhouse-1")
    for _ in range(2):
        notices.after_sending(daily.co, "greenhouse-1")
    assert said == [f"{notices.NOT_SENT}\n{_link(app)}"]
    form.form["seen"] = "v1"                     # another yes, another day, and the same thing happens to it
    go()
    applications.withdraw(applications.load("greenhouse-1"), "It has changed.")
    applications.keep_told("greenhouse-1", notices.about(daily.app(1))[0])
    daily.later("greenhouse-1", -100)
    notices.after_sending(daily.co, "greenhouse-1")
    assert said == [f"{notices.NOT_SENT}\n{_link(app)}"]
    go({"outcome": "not_sent", "why": "refused", "page": "", "picture": ""})
    apply_form.send(daily.co, "greenhouse-1")
    notices.after_sending(daily.co, "greenhouse-1")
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
    notices.after_sending(daily.co, "greenhouse-1")
    assert capsys.readouterr().out == ""
    monkeypatch.setenv(notices.WEBHOOK_ENV, "https://discord.example/x")
    notices.after_sending(daily.co, "greenhouse-1")        # no such record

    def broken(app):
        raise RuntimeError("Globex")
    monkeypatch.setattr(notices, "about", broken)
    monkeypatch.setattr(applications, "load", lambda app_id: {"id": app_id})
    notices.after_sending(daily.co, "greenhouse-1")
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
    with pytest.raises(Refused, match="search.local.yml"):
        say(local, "applications: [\n")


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


def test_one_that_wanted_a_code_is_never_started_again_by_the_day(daily):
    """Only the person may ask for that."""
    form = daily.role(1)
    daily.run()
    app = _approve(daily, 1)
    applications.begin(app, 5)
    applications.save(app, BY_HAND, form_runner.WHY["code"])
    assert applications.wanted_a_code(app)
    before = len(form.modes())
    for _ in range(2):
        daily.run()
    assert len(form.modes()) == before and daily.app(1)["state"] == BY_HAND and applications.sent_at(app["id"])


def test_a_board_that_is_busy_all_the_time_is_no_fault(daily, monkeypatch):
    """The person is sending others: the day goes on without filling any in, what waits for
    them still counts, and nobody is told that something is broken."""
    waited, hold = [], applications.one_at_a_time

    def busy(wait=0, *a, **k):
        waited.append(wait)
        raise Refused(applications.BUSY)
    daily.role(1)
    daily.run()
    monkeypatch.setattr(applications, "one_at_a_time", busy)
    second = daily.role(2)
    [text] = daily.run()
    assert text.startswith("1 application is waiting for you.\nThe board was busy with other applications, so no forms were "
                           "filled in today.\n1 role is ready to apply to by hand") and "couldn't" not in text and "log" not in text
    assert daily.code == 0 and daily.by_hand() == ["Co 2"] and second.modes() == []
    assert waited == [applications.LONGEST_WAIT]     # once, and for as long as the board's own sends wait


    def free(wait=0, *a, **k):
        waited.append(wait)
        return hold(wait, *a, **k)
    monkeypatch.setattr(applications, "one_at_a_time", free)
    daily.run()
    # Every turn waits as long: the sends queued on the board may go before any of them.
    assert second.modes() == ["read", "prepare"] and len(waited) > 3 and set(waited) == {applications.LONGEST_WAIT}


@pytest.mark.parametrize("now", ["filter:\n  never_apply: [Initech, Co 1]\n oops: [\n", ON.replace("prepare: true", "prepare: false")])
def test_settings_changed_while_it_waits_for_the_board_count(daily, monkeypatch, now):
    daily.role(1)
    daily.run()
    form, hold = daily.role(2), applications.one_at_a_time

    def an_hour(*a, **k):
        daily.desk.settings.write_text(now, encoding="utf-8")
        return hold(*a, **k)
    monkeypatch.setattr(applications, "one_at_a_time", an_hour)
    [text] = daily.run()
    assert form.modes() == [] and daily.app(2) is None
    if "oops" in now:
        assert text.startswith("Your search settings can't be read, so nothing was got ready today.")
        assert daily.built == ["Co 1"] and daily.by_hand() == [] and daily.code == 1
    else:
        assert text.startswith("1 role is ready to apply to by hand") and daily.code == 0


@pytest.mark.parametrize("then", ["", "stop"])
def test_one_the_person_approves_while_its_kit_is_refreshed_is_no_failure(daily, monkeypatch, then):
    daily.role(1)
    daily.run()
    with_kit = apply_form.with_kit

    def meanwhile(*a, **k):
        _approve(daily, 1)
        if then:
            applications.stop()
        return with_kit(*a, **k)
    monkeypatch.setattr(apply_form, "with_kit", meanwhile)
    monkeypatch.setattr(apply_form, "outdated", lambda *a, **k: True)
    said = " ".join(daily.run())
    assert "couldn't" not in said and daily.code == 0
    assert ("Applications are stopped" in said) == bool(then)
    assert packets._load(daily.co)[packets.FAILED] == {}


def test_a_form_they_had_to_answer_for_first_counts_as_filled_in(daily, monkeypatch):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    form = daily.role(1, None, NAME, RESUME, q("question_5", "How many years of Python do you have?"))
    daily.run()
    _answer(daily, 1, "How many years of Python do you have?", "Three.")
    daily.role(2)
    run = apply_form._run

    def busy(app, mode, **job):
        if app["id"] != "greenhouse-1":
            raise Refused(applications.BUSY)
        return run(app, mode, **job)
    monkeypatch.setattr(apply_form, "_run", busy)
    text = daily.run()[0]
    assert form.modes()[-1] == "prepare" and daily.app(1)["state"] == READY
    assert "so no more forms were filled in today." in text


def test_a_board_that_gets_busy_while_it_runs_is_no_fault(daily, monkeypatch):
    monkeypatch.setattr(packets, "candidates", _in_order(packets.candidates))
    forms, run = [daily.role(n) for n in range(1, 4)], apply_form._run

    def busy(app, mode, **job):
        if app["id"] != "greenhouse-1":
            raise Refused(applications.BUSY)
        return run(app, mode, **job)
    monkeypatch.setattr(apply_form, "_run", busy)
    text = daily.run()[0]
    assert "so no more forms were filled in today." in text and "couldn't" not in text and daily.code == 0
    monkeypatch.setattr(apply_form, "_run", run)
    daily.run()
    assert [form.modes() for form in forms] == [["read", "prepare"]] * 3     # none sits it out


def test_nobody_waits_for_the_board_when_no_form_is_to_be_filled_in(daily, monkeypatch):
    waited = []

    def busy(wait=0, *a, **k):
        waited.append(wait)
        raise Refused(applications.BUSY)
    daily.role(1)
    daily.run()
    daily.desk.settings.write_text(ON.replace("prepare: true", "prepare: false"), encoding="utf-8")
    monkeypatch.setattr(applications, "one_at_a_time", busy)
    assert daily.run() == [] and waited == [0] and daily.code == 0       # nor is there anything to say


def test_an_owner_is_told_whom_to_ask_and_not_to_read_a_log(monkeypatch):
    monkeypatch.setenv("UI_REMOTE_OWNER", "pat")
    for day in (packets.Day(trouble=packets.UNREADABLE), packets.Day(trouble=packets.BLOCKED, in_a_row=packets.MAX_FAILURES)):
        text = packets.message(day)
        assert "today. Ask whoever runs this server." in text and "log" not in text
