"""Filling in and sending an application: every rule that stops one, with a stand-in
for the form filler, and at the end the whole of it in a real browser against the
made-up employer of tests/practice_employer.py, who counts what arrives."""
from __future__ import annotations

import base64
import contextlib
import json
import re
import runpy
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import (ai_check, applications, apply_form, apply_kit, apply_mode, auto_apply, employer_posting, form_answers, form_runner, kit_files,
                      notices, search_config, state_sync)
from pipeline.app import data, reset
from pipeline.applications import APPLIED, BY_HAND, CODE, OPEN, READY, SENDING, UNCONFIRMED, Refused
from tests import practice_employer
from tests.test_form_runner import browser, practice  # noqa: F401 - fixtures

LOOK_UP = apply_kit._look_up_employer            # conftest replaces it in every test
FORM = "https://job-boards.greenhouse.io/globex/jobs/77"
JD = "Globex moves data between warehouses. You will keep its Python services healthy."
PICTURE = base64.b64encode(b"a picture").decode()
SETTINGS = "filter:\n  never_apply: [Initech]\napplications:\n  hidden_check: send\n"


def q(key, label="", kind="text", *, required=True, options=None, many=False, hint="", lookup=False, max=0):
    return {"key": key, "kind": kind, "label": label, "hint": hint, "required": required, "many": many,
            "max": max, "options": options, "lookup": lookup, "disabled": False}


NAME, EMAIL = q("first_name", "First Name"), q("email", "Email")
RESUME = q("resume", "Resume/CV", "file")
WHY = q("question_1", "Why Globex?")
GENDER = q("gender", "Gender", "list", required=False, options=["Female", "Male", "Decline to self-identify"])
AGREE = q("consent", "", "choice", many=True, options=["I agree to let Globex store my data."])


class Filler:
    """Stands in for `apply_form._run`: a form that asks `questions`, and `more` when it
    is filled in. `ends` says how a send ends once it was told to go, and `codes` how often
    the employer's site first wants the code it emailed them."""

    def __init__(self, *questions, more=(), ends=None, prepare=None, read=None, codes=0, **form):
        self.codes, self.given, self.seconds = codes, [], 60
        self.questions, self.more, self.runs = list(questions), list(more), []
        self.ends = ends or {"outcome": "confirmed", "page": "Thank you", "picture": PICTURE}
        self.on_prepare, self.on_read = prepare, read
        self.form = {"company": "Globex", "title": "Data Engineer", "place": "Dallas, TX", "check": "hidden", "seen": "v1",
                     "words": ["Apply for this job", "Data Engineer", JD], **form}
        self.sent = 0

    def __call__(self, app, mode, *, ready=None, code=None, **job):
        self.runs.append((mode, job))
        for a in (job.get("answers") or {}).values():
            if "file" in a:
                apply_form._attached(app, a["file"])
        form = {**self.form, "questions": self.questions}
        if mode == "read":
            return {"done": self.on_read} if self.on_read else {"form": form, "done": {"outcome": "read"}}
        covered = {*job["answers"], *job["blank"]}
        if open_ := [x for x in self.more if x["key"] not in covered]:
            return {"form": form, "done": {"outcome": "not_sent", "why": "unanswered", "detail": open_}}
        filled = {"held": {k: ["…"] for k in job["answers"]}, "added": self.more, "later": [], "picture": PICTURE}
        if mode == "prepare":
            return {"form": form, "held": filled, "done": self.on_prepare or {"outcome": "prepared"}}
        if form["seen"] != job["seen"]:
            return {"form": form, "done": {"outcome": "not_sent", "why": "changed"}}
        ready(filled)
        self.sent += 1
        for n in range(self.codes):
            if not code:
                return {"form": form, "ready": filled, "done": {"outcome": "not_sent", "why": "code"}}
            said = code({"to": "p***@example.com", "length": 8, "wrong": n > 0, "seconds": self.seconds})
            self.given.append((said, applications.load(app["id"])["state"]))
            if not said:
                return {"form": form, "ready": filled, "done": {"outcome": "not_sent", "why": "no_code"}}
        return {"form": form, "ready": filled, "done": self.ends}

    def modes(self):
        return [mode for mode, _ in self.runs]


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A person's checkout with one evaluated role on the board, its kit built."""
    co = tmp_path / "career-ops"
    for folder in ("config", "data"):
        (co / folder).mkdir(parents=True)
    (co / "config" / "profile.yml").write_text(
        "candidate:\n  full_name: Pat Doe\n  email: pat@example.com\n  phone: 214 555 0100\n  location: Dallas, TX\n"
        "location: {city: Dallas, state: TX, country: United States}\n", encoding="utf-8")
    (tmp_path / "config").mkdir()
    settings = tmp_path / "config" / "search.yml"
    settings.write_text(SETTINGS, encoding="utf-8")
    monkeypatch.setattr(search_config, "ROOT", tmp_path)
    monkeypatch.delenv("SEARCH_CONFIG", raising=False)
    monkeypatch.setenv("HANDOFF_OUT_DIR", str(tmp_path / "handoff"))
    monkeypatch.setenv("CAREER_OPS_PATH", str(co))
    tracker = co / "data" / "applications.md"

    def board(*rows):
        head = "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n|---|---|---|---|---|---|---|---|---|\n"
        tracker.write_text(head + "".join(
            f"| {n} | 2026-12-01 | {company} | {role} | 4.4/5 | {status} | ❌ | [{n}](reports/{n}-x.md) | {url} |\n"
            for n, (company, role, url, status) in enumerate(rows, 1)), encoding="utf-8")

    def row(num="1"):
        return next(r for r in state_sync.board_rows(tracker) if r["num"] == num)

    def build(career_ops, root, row, **_):
        desk.built += 1
        job = apply_form.job_for_row(row)
        folder = kit_files.kit_dir(co, job.url, job.role)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / kit_files.RESUME_PDF).write_bytes(b"%PDF a made-up resume")
        kit_files.write_marker(folder / kit_files.RESUME_MARKER, job.role)
        kit_files.save_jd(co, job.url, job.role, desk.jd)
        kit_files.write_kit_json(folder, {"company": job.company})
        return {"built": True, "notes": []}
    monkeypatch.setattr(apply_kit, "build", build)

    def filler(*questions, **how):
        desk.filler = Filler(*(questions or (NAME, EMAIL, RESUME)), **how)
        monkeypatch.setattr(apply_form, "_run", desk.filler)
        return desk.filler

    def ready(num="1"):
        """Read and filled in, with whatever it asks answered already."""
        app = apply_form.start(co, row(num))
        return apply_form.fill_in(co, app) if app["state"] == OPEN else app

    def send(app):
        applications.approve(app, applications.digest(app))
        return apply_form.send(co, app["id"])

    def type_in(*said):
        """Go through it at the keyboard. Every question asked, in order."""
        asked, answers = [], list(said)

        def ask(prompt):
            asked.append(prompt)
            return answers.pop(0)
        desk.code = apply_form.apply_to(co, "1", ask)
        assert not answers, f"never asked for {answers}"
        return asked
    desk = SimpleNamespace(co=co, tracker=tracker, settings=settings, board=board, row=row, filler=filler, ready=ready,
                           send=send, type_in=type_in, jd=JD, tmp=tmp_path, built=0)
    board(("Globex", "Data Engineer", FORM, "Evaluated"))
    return desk


def _applied_already(desk, other):
    """The board shows `other` as applied to. What a yes given before that comes to."""
    desk.filler()
    app = desk.ready()
    desk.board(("Globex", "Data Engineer", FORM, "Evaluated"), other)
    return desk.send(app)


@pytest.mark.parametrize("other,asks", [
    (("Globex", "Data Engineer", "https://www.linkedin.com/jobs/view/4000000001", "Applied"), True),
    (("Globex Inc", "Platform Person", FORM + "?gh_src=x", "Interview"), True),              # the same posting
    (("Globex Inc", "Platform Person", "https://careers.globex.example/jobs?gh_jid=77", "Applied"), True),
    (("Globex", "Senior Data Engineer", "https://www.linkedin.com/jobs/view/4000000001", "Applied"), True),
    (("Globex (US)", "Data Engineer", "https://www.linkedin.com/jobs/view/4000000001", "Applied"), True),
    (("Globex", "Data Engineer", "https://www.linkedin.com/jobs/view/4000000001", "Discarded"), False),
    (("Globex", "Platform Person", "https://www.linkedin.com/jobs/view/4000000001", "Applied"), False)])
def test_one_applied_to_by_hand_elsewhere_is_asked_about_first(desk, other, asks):
    app = _applied_already(desk, other)
    assert (app["state"], desk.filler.sent) == ((OPEN, 0) if asks else (APPLIED, 1))
    assert ["already applied" in a["text"] for a in app["asks"]] == [True] * asks


def test_an_employers_posting_on_its_own_site_names_the_same_job(desk):
    """Found on LinkedIn, applied to by hand, and its kit knows the employer's own link."""
    desk.filler()
    app = desk.ready()
    found = ("Globex Inc", "Platform Person", "https://www.linkedin.com/jobs/view/4000000001", "Applied")
    desk.board(("Globex", "Data Engineer", FORM, "Evaluated"), found)
    employer_posting._save(desk.co, apply_form.job_for_row(desk.row("2")), employer_posting.Posting(
        employer_posting.CONFIRMED, url="https://careers.globex.example/jobs?gh_jid=77", checked="2026-12-01T00:00:00+00:00"))
    assert "already applied" in desk.send(app)["asks"][0]["text"] and desk.filler.sent == 0


def test_a_new_resume_never_touches_the_one_on_record(desk):
    """The computer goes off between the copy and the save: what was approved still goes."""
    desk.filler()
    app = desk.ready()
    job = apply_form.job_for_row(desk.row())
    (kit_files.kit_dir(desk.co, job.url, job.role) / kit_files.RESUME_PDF).write_bytes(b"%PDF another")
    apply_form._copy_files(desk.co, desk.row(), job, applications.load(app["id"]), owner=False)
    assert desk.send(app)["state"] == APPLIED


def test_a_fault_on_this_computer_is_no_verdict_on_the_form(desk):
    desk.filler()
    (applications.DIR).mkdir(exist_ok=True)
    (applications.DIR / applications.SELF_ID).write_text("{", encoding="utf-8")
    with pytest.raises(Refused, match="self-identification.json"):
        apply_form.read_form(desk.co, desk.row())
    assert applications.names() == []


def test_the_form_fillers_errors_go_where_ours_do(desk, monkeypatch, tmp_path, capfd):
    """The daily run keeps its own in a log: they can hold a home folder's name."""
    monkeypatch.setattr(apply_form, "RUNNER", (sys.executable, "-c", "import sys; sys.stderr.write('[form] /home/pat')"))
    with open(tmp_path / "log", "w", encoding="utf-8") as log, contextlib.redirect_stderr(log), \
            pytest.raises(Refused, match="didn't answer, so nothing was filled in or sent. Try again in a few minutes.$"):
        apply_form._run({"url": FORM}, "read")
    assert (tmp_path / "log").read_text(encoding="utf-8") == "[form] /home/pat" and "pat" not in capfd.readouterr().err


def test_what_changed_meanwhile_is_not_undone(desk):
    """The daily run and the board work on the same record. The one that read it first
    gives up, before it opens the form or replaces a file."""
    desk.filler()
    old = desk.ready()
    applications.save(applications.load(old["id"]))
    job = apply_form.job_for_row(desk.row())
    (kit_files.kit_dir(desk.co, job.url, job.role) / kit_files.RESUME_PDF).write_bytes(b"%PDF another")
    kept, runs = applications.folder(old["id"]) / old["files"]["resume"]["path"], len(desk.filler.runs)
    before = kept.read_bytes()
    for again in (lambda: apply_form.with_kit(desk.co, desk.row(), old), lambda: apply_form.fill_in(desk.co, old)):
        with pytest.raises(Refused):
            again()
    assert kept.read_bytes() == before and len(desk.filler.runs) == runs


def _items(desk, app):
    job = apply_form.job_for_row(desk.row())
    return {i["label"]: i for i in apply_form.sort_out(desk.co, job, app)}


def _answer(desk, app, label, said):
    apply_form.answer(desk.co, apply_form.job_for_row(desk.row()), app, _items(desk, app)[label], said)


# ── the plain case ───────────────────────────────────────────────────────────

def test_an_approved_application_is_sent_once_and_marked_applied(desk):
    filler = desk.filler()
    app = desk.ready()
    assert app["state"] == READY and filler.modes() == ["read", "prepare"]
    assert filler.runs[1][1]["answers"] == {"first_name": {"text": "Pat"}, "email": {"text": "pat@example.com"},
                                            "resume": {"file": "resume"}}
    app = desk.send(app)
    assert app["state"] == APPLIED and app["on_board"] and filler.sent == 1
    assert desk.row()["status"] == "Applied"
    folder = applications.folder("greenhouse-77")
    assert (folder / "filled.jpg").read_bytes() == (folder / "sent.jpg").read_bytes() == b"a picture"
    assert applications.load("greenhouse-77")["said"] == "Thank you"


def test_at_the_keyboard(desk, capsys):
    filler = desk.filler(NAME, RESUME, WHY)
    asked = desk.type_in("Because it moves data.", "send")
    assert desk.code == 0 and filler.sent == 1 and len(asked) == 2
    shown = capsys.readouterr().out
    assert "Because it moves data." in shown and "Pat Doe - Resume.pdf" in shown and "Sent." in shown


@pytest.mark.parametrize("said", ["", "yes", "Send it"])
def test_only_the_word_send_sends(desk, said):
    filler = desk.filler()
    desk.type_in(*([said] if not said else [said, ""]))
    assert filler.sent == 0 and applications.load("greenhouse-77")["state"] == READY


def test_an_answer_can_be_changed_before_it_is_sent(desk):
    filler = desk.filler(NAME, WHY)
    desk.type_in("First thought.", "2", "Second thought.", "send")
    assert filler.runs[-1][1]["answers"]["question_1"] == {"text": "Second thought."}


# ── what stops one ───────────────────────────────────────────────────────────

def test_a_company_on_the_never_apply_list(desk):
    filler = desk.filler()
    desk.board(("Initech, Inc.", "Data Engineer", FORM, "Evaluated"))
    with pytest.raises(Refused, match="never-apply"):
        desk.ready()
    assert filler.runs == []


def test_a_form_that_turns_out_to_be_theirs(desk):
    desk.filler(company="Initech")
    with pytest.raises(Refused, match="never-apply"):
        desk.ready()


def test_a_company_put_on_the_list_after_the_yes(desk):
    filler = desk.filler()
    app = desk.ready()
    desk.settings.write_text(SETTINGS.replace("[Initech]", "[Initech, Globex]"), encoding="utf-8")
    with pytest.raises(Refused, match="never-apply"):
        desk.send(app)
    assert filler.sent == 0


@pytest.mark.parametrize("text", ["", "filter: {}\n", "filter: {never_apply: 7}\n", "filter: {never_apply: ['-']}\n",
                                  "filter: [\n", "- a list\n", "filter: {never_apply: []}\napplications: {per_day: many}\n",
                                  "filter: {never_apply: []}\napplications: {hidden_check: yes}\n"])
def test_settings_that_cannot_be_read_stop_everything(desk, text):
    desk.filler()
    desk.settings.write_text(text, encoding="utf-8")
    with pytest.raises(Refused):
        desk.ready()


def test_the_more_cautious_of_two_settings_files_counts(desk):
    desk.settings.write_text(SETTINGS + "  per_day: 3\n", encoding="utf-8")
    (desk.tmp / "config" / "search.local.yml").write_text(
        "filter: {never_apply: Hooli}\napplications: {per_day: 2, hidden_check: stop}\n", encoding="utf-8")
    assert apply_form.read_rules() == apply_form.Rules(("Initech", "Hooli"), 2, False, 2)
    desk.settings.write_text("filter: {never_apply: []}\n", encoding="utf-8")
    assert apply_form.read_rules().never == ("Hooli",)


@pytest.mark.parametrize("config,asked,most,places", [("", {}, 5, None), ("", {"per_day": 12}, 12, None), ("", {"per_day": 12, "on": True}, 12, None),
                                                      ("", {"per_day": 1, "on": True}, 5, None), ("  per_day: 3\n", {"per_day": 12, "on": True}, 3, 3),
                                                      ("  per_day: 8\n", {"per_day": 2, "on": True}, 8, 8), ("  per_day: 0\n", {"per_day": 12}, 0, 0)])
def test_more_a_day_can_be_asked_for_on_the_board(desk, config, asked, most, places):
    """A number the person put in the search config stays the most. The standard one makes way."""
    desk.settings.write_text(SETTINGS + config, encoding="utf-8")
    applications.set_auto(asked)
    rules = apply_form.read_rules()
    assert (rules.per_day, rules.places) == (most, places)


def test_an_unknown_question_waits_for_the_person(desk):
    filler = desk.filler(NAME, WHY)
    app = desk.ready()
    assert app["state"] == OPEN and filler.modes() == ["read"]
    _answer(desk, app, "Why Globex?", "It moves data.")
    assert desk.ready()["state"] == READY


@pytest.mark.parametrize("why", ["check", "login", "code", "closed", "pages", "not_supported", "moved"])
def test_what_the_page_shows_can_make_it_the_persons(desk, why):
    desk.filler(read={"outcome": "not_sent", "why": why})
    app = desk.ready()
    assert (app["state"], app["why"]) == (BY_HAND, form_runner.WHY[why])


@pytest.mark.parametrize("why", ["check", "code", "refused", "slow"])
def test_a_no_after_the_go_is_not_tried_again(desk, why):
    filler = desk.filler(ends={"outcome": "not_sent", "why": why})
    app = desk.send(desk.ready())
    assert app["state"] == BY_HAND and desk.row()["status"] == "Evaluated"
    with pytest.raises(Refused, match="isn't sent again"):
        desk.ready()
    assert filler.sent == 1


@pytest.mark.parametrize("question", [q("ssn", "Social Security Number"), q("dob", "Date of birth", required=False),
                                      q("pass", "Password", "secret"), q("box", "Drawn", "unknown"),
                                      q("work", "Work sample", "file"), q("school--0", "School", "list", lookup=True)])
def test_what_it_may_not_or_cannot_fill_in(desk, question):
    filler = desk.filler(NAME, question)
    app = desk.ready()
    assert app["state"] == BY_HAND and question["label"] in app["why"] and filler.modes() == ["read"]


def test_what_only_the_person_can_say_is_asked_each_time(desk):
    before = q("question_9", "Have you ever worked for Globex?", "list", options=["Yes", "No"])
    desk.filler(NAME, before)
    app = desk.ready()
    assert app["state"] == OPEN
    with pytest.raises(Refused, match="own answers"):
        _answer(desk, app, before["label"], "Never")
    _answer(desk, app, before["label"], "no")
    assert desk.ready()["answers"]["question_9"] == {"pick": ["No"]}
    assert not form_answers._approved_path().exists()


def test_a_certification_needs_a_yes_of_its_own(desk, capsys):
    line = "By submitting this form you certify that all of it is true."
    posted = "By clicking “Submit Application,” you acknowledge the Globex Privacy Notice."
    filler = desk.filler(NAME, AGREE, words=[f"First Name* {AGREE['options'][0]} {line} Submit", "Data Engineer", f"{JD} {posted}"])
    asked = desk.type_in("yes", "")
    assert filler.modes() == ["read"] and len(asked) == 2
    shown = capsys.readouterr().out
    assert line in shown and posted in shown
    asked = desk.type_in("yes", "1", "send")
    assert filler.sent == 1 and applications.load("greenhouse-77")["agreed"] == [line, posted]


def test_a_new_certification_since_the_yes(desk):
    filler = desk.filler()
    app = desk.ready()
    app["words"][0] += " By applying you agree to be recorded."
    applications.save(app)
    assert desk.send(app)["state"] == OPEN and filler.sent == 0


def test_a_site_whose_terms_ban_automation(desk, monkeypatch):
    filler = desk.filler()
    monkeypatch.setattr(apply_mode, "SYSTEMS", (apply_mode.HiringSystem(
        "Greenhouse", ("greenhouse.io",), "packet", "its terms ban it", "No robots."),))
    app = desk.ready()
    assert app["state"] == BY_HAND and "No robots." in app["why"] and filler.modes() == ["read"]
    assert desk.built == 0                       # and no AI calls were spent on it


@pytest.mark.parametrize("where", ["posting", "form"])
def test_a_posting_that_turns_automation_away(desk, where):
    said = "Applications submitted by bots will be rejected."
    if where == "posting":
        desk.jd = f"{JD} {said}"
    desk.filler(words=["Apply", "Data Engineer", f"{JD} {said if where == 'form' else ''}"])
    app = desk.ready()
    assert app["state"] == BY_HAND and said in app["why"]


def test_a_form_that_changed_is_shown_again(desk):
    filler = desk.filler()
    app = desk.ready()
    filler.form["seen"] = "v2"
    app = desk.send(app)
    assert app["state"] == OPEN and app["approved"] == "" and filler.sent == 0
    assert desk.send(desk.ready())["state"] == APPLIED


def test_the_days_limit(desk):
    desk.settings.write_text(SETTINGS + "  per_day: 1\n", encoding="utf-8")
    second = FORM.replace("77", "78")
    desk.board(("Globex", "Data Engineer", FORM, "Evaluated"), ("Hooli", "Data Engineer", second, "Evaluated"))
    filler = desk.filler()
    desk.send(desk.ready())
    filler.form["company"] = "Hooli"
    app = desk.ready("2")
    with pytest.raises(Refused, match="1 application was sent today, and the most in a day is 1."):
        desk.send(app)
    assert filler.sent == 1 and applications.load("greenhouse-78")["state"] == READY


@pytest.mark.parametrize("when", ["before", "after the yes", "at the last moment"])
def test_the_stop_switch(desk, when, monkeypatch):
    filler = desk.filler()
    if when != "before":
        app = desk.ready()
    if when == "at the last moment":
        begin = applications.begin
        monkeypatch.setattr(applications, "begin", lambda *a: ((applications.DIR / applications.STOP).touch(), begin(*a)))
    else:
        applications.stop()
    with pytest.raises(Refused, match="stopped"):
        desk.ready() if when == "before" else desk.send(app)
    assert filler.sent == 0
    applications.resume()
    monkeypatch.undo() if when == "at the last moment" else None


def test_a_hidden_check_is_only_sent_past_when_the_settings_say_so(desk):
    desk.settings.write_text("filter: {never_apply: []}\n", encoding="utf-8")
    filler = desk.filler()
    app = desk.ready()
    assert app["state"] == BY_HAND and filler.modes() == ["read"]
    filler.form["check"] = "off"
    assert desk.send(desk.ready())["state"] == APPLIED and filler.runs[-1][1]["hidden_check"] == "stop"


def test_a_role_that_is_not_waiting_for_an_application(desk):
    desk.filler()
    desk.board(("Globex", "Data Engineer", FORM, "Applied"))
    with pytest.raises(Refused, match="Applied"):
        desk.ready()


@pytest.mark.parametrize("how,why", [
    ({"company": "Hooli"}, "the form is Hooli's"), ({"title": "Sales Lead"}, "for Sales Lead"),
    ({"words": ["Apply", "", "Our client is hiring a Data Engineer."]}, "recruiter"),
    ({"words": ["Apply", "", f"{JD} Customers include Initech."]}, "never-apply list")])
def test_what_it_asks_about_first(desk, how, why):
    filler = desk.filler(**how)
    app = desk.ready()
    [asked] = app["asks"]
    assert app["state"] == OPEN and why in asked["text"] and asked["why"] == "first"
    apply_form.agree(app, asked["text"])
    assert desk.send(desk.ready())["state"] == APPLIED and filler.sent == 1


# ── never twice ──────────────────────────────────────────────────────────────

REMOTE_US = "searches:\n  - {name: r, is_remote: true, location: United States, country_indeed: USA}\n"


@pytest.mark.parametrize("searches, place, text, asks", [
    (REMOTE_US, "Remote, Canada", "", True), (REMOTE_US, "Remote, US", "", False), (REMOTE_US, "London", "", False),
    (REMOTE_US, "Remote, Canada", "This role is open to candidates residing in the US or Canada.", False),
    (REMOTE_US + "  - {name: c, country_indeed: Canada}\n", "Remote, Canada", "", False), ("", "Remote, Canada", "", False)])
def test_a_form_for_people_in_another_country_is_asked_about_first(desk, searches, place, text, asks):
    desk.settings.write_text(searches + SETTINGS, encoding="utf-8")
    desk.filler(place=place, words=["Apply for this job", JD, *filter(None, [text])])
    app = desk.ready()
    assert [a["text"] for a in app["asks"]] == ["It is outside the places you search: Canada."] * asks
    assert app["state"] == (OPEN if asks else READY)


def test_one_posting_found_on_two_boards_is_one_application(desk):
    desk.board(("Globex", "Data Engineer", FORM, "Evaluated"), ("Globex Inc.", "Data Engineer", f"{FORM}?gh_src=x", "Evaluated"))
    filler = desk.filler()
    desk.send(desk.ready())
    with pytest.raises(Refused, match="was sent"):
        desk.ready("2")
    assert filler.sent == 1


def test_the_same_title_there_again_is_asked_about(desk):
    desk.board(("Globex", "Data Engineer", FORM, "Evaluated"), ("Globex", "Data Engineer", FORM.replace("77", "78"), "Evaluated"))
    desk.filler()
    desk.send(desk.ready())
    assert "for this title there" in desk.ready("2")["asks"][0]["text"]


def test_sending_is_on_the_disk_before_the_go(desk):
    filler = desk.filler()
    app, seen = desk.ready(), []
    call = Filler.__call__

    def told(self, app_, mode, *, ready=None, **job):
        return call(self, app_, mode, ready=ready and (lambda e: (ready(e), seen.append(applications.load(app["id"])["state"]))), **job)
    filler.__class__ = type("Told", (Filler,), {"__call__": told})
    desk.send(app)
    assert seen == ["sending"]


def test_one_that_was_cut_off_while_sending_is_never_sent_again(desk):
    filler = desk.filler()
    app = desk.ready()
    applications.approve(app, applications.digest(app))
    applications.begin(app, 5)                   # and the machine goes down
    with pytest.raises(Refused, match="may have been sent"):
        desk.ready()
    assert applications.load(app["id"])["state"] == UNCONFIRMED and filler.sent == 0


def test_another_window_cannot_send_it_again(desk):
    filler = desk.filler(NAME, WHY)
    app = desk.ready()
    _answer(desk, app, "Why Globex?", "It moves data.")
    app = desk.ready()
    other = json.loads(json.dumps(app))          # the same application, open in a second window
    assert desk.send(app)["state"] == APPLIED
    desk.board(("Globex", "Data Engineer", FORM, "Evaluated"))
    for step in (lambda: applications.save(other), lambda: _answer(desk, other, "Why Globex?", "Again."),
                 lambda: apply_form.fill_in(desk.co, other), lambda: applications.approve(other, applications.digest(other)),
                 lambda: applications.begin({**other, "state": "approved", "approved": applications.digest(other)}, 5)):
        with pytest.raises(Refused, match="was sent"):
            step()
    # Even with the record itself put back to before it was sent.
    (applications.folder(app["id"]) / "application.json").write_text(json.dumps(other), encoding="utf-8")
    with pytest.raises(Refused, match="may have been sent"):
        apply_form.send(desk.co, app["id"])
    assert filler.sent == 1 and applications.sent_today() == 1


def test_two_at_the_same_instant(desk, monkeypatch):
    """Neither sees the other's when it looks: only one can make the file."""
    desk.filler()
    app = desk.ready()
    applications.approve(app, applications.digest(app))
    monkeypatch.setattr(applications, "refuse_if_sent", lambda app_id: None)
    monkeypatch.setattr(applications, "refuse_if_changed", lambda app: None)
    applications.begin(dict(app), 5)
    with pytest.raises(FileExistsError):
        applications.begin(dict(app), 5)


def test_a_role_applied_to_by_hand_in_the_meantime(desk):
    filler = desk.filler()
    app = desk.ready()
    desk.board(("Hooli", "Other", "https://hooli.example/1", "Evaluated"), ("Globex", "Data Engineer", FORM, "Applied"))
    with pytest.raises(Refused, match="Applied"):
        desk.send(app)
    desk.board(("Hooli", "Other", "https://hooli.example/1", "Evaluated"))
    with pytest.raises(Refused, match="no roles"):
        desk.send(applications.load(app["id"]))
    assert filler.sent == 0


def test_ctrl_c_after_the_go(desk):
    filler = desk.filler()
    app = desk.ready()
    filler.ends = property()                     # anything at all goes wrong
    call = Filler.__call__

    def cut(self, *a, **k):
        call(self, *a, **k)
        raise KeyboardInterrupt
    filler.__class__ = type("Cut", (Filler,), {"__call__": cut})
    with pytest.raises(KeyboardInterrupt):
        desk.send(app)
    assert applications.load(app["id"])["state"] == UNCONFIRMED


# ── the code the employer's site emails them ─────────────────────────────────

def _history(app):
    return [was["state"] for was in applications.load(app["id"])["history"]]


def test_the_code_from_their_email_at_the_keyboard(desk, capsys):
    desk.filler(codes=2)
    asked = desk.type_in("send", "AB12", "AB12-CD34", " ab12 cd34 ")
    [app] = applications.everything()
    assert app["state"] == APPLIED and _history(app)[-6:] == ["approved", SENDING, CODE, SENDING, CODE, SENDING, APPLIED][-6:]
    # On record as on its way before it is handed over, since it may arrive from then on.
    assert desk.filler.given == [("AB12CD34", SENDING), ("ab12cd34", SENDING)] and desk.filler.sent == 1
    said = capsys.readouterr().out
    assert "emailed a code to p***@example.com" in said and "8 letters and digits. This has 4" in said and "didn't take that code" in said
    assert len([a for a in asked if "The code" in a]) == 3
    kept = b"".join(p.read_bytes() for p in applications.DIR.rglob("*") if p.is_file())
    assert b"AB12CD34" not in kept and b"ab12cd34" not in kept


@pytest.mark.parametrize("why", ["none in time", "rather by hand", "stopped", "skipped", "never apply", "ctrl-c"])
def test_without_the_code_it_is_certain_that_nothing_was_sent(desk, why):
    desk.filler(codes=1)
    app = desk.ready()
    applications.approve(app, applications.digest(app))

    def code(app):
        assert applications.load(app["id"])["state"] == CODE
        if why == "none in time":
            return ""
        if why == "rather by hand":
            raise Refused(apply_form.RATHER_BY_HAND)
        if why == "ctrl-c":
            raise KeyboardInterrupt
        if why == "stopped":
            assert applications.stop() is False  # not on its way: it can still be held
        elif why == "skipped":
            desk.board(("Globex", "Data Engineer", FORM, "SKIP"))
        else:
            desk.settings.write_text(SETTINGS.replace("Initech", "Globex"), encoding="utf-8")
        return "AB12cd34"
    with contextlib.suppress(Refused, KeyboardInterrupt):
        apply_form.send(desk.co, app["id"], code=code)
    app = applications.load(app["id"])
    assert app["state"] == BY_HAND and app["why"] and not any(said for said, _ in desk.filler.given)
    applications.resume()
    with pytest.raises(Refused):                 # and it isn't tried again by itself
        apply_form.send(desk.co, app["id"], code=code)
    assert desk.filler.sent == 1


def _sent_without_a_code(desk, code=None, **how):
    """One that was approved and told to go. `code` is what they give the employer's site."""
    desk.filler(**{"codes": 1, **how})
    app = desk.ready()
    applications.approve(app, applications.digest(app))
    apply_form.send(desk.co, app["id"], code=code)
    return applications.load(app["id"])


@pytest.mark.parametrize("code", [None, lambda app: ""], ids=["a version that can't ask", "none in time"])
def test_one_that_only_wanted_a_code_can_go_again_when_they_ask(desk, code):
    app = _sent_without_a_code(desk, code)
    (applications.folder(app["id"]) / "sent.jpg").write_bytes(b"the page that wanted a code")
    first = applications.sent_at(app["id"])
    assert app["state"] == BY_HAND and first
    with pytest.raises(Refused, match="unless you ask for it"):
        desk.ready()                             # what the daily run and every other caller get
    app = apply_form.start(desk.co, desk.row(), again=True)
    assert app["state"] == OPEN and app["tries"] == [first] and not applications.sent_at(app["id"])
    assert not (applications.folder(app["id"]) / "sent.jpg").exists() and applications.sent_today() == 1
    [ask] = app["asks"]
    assert ask["why"] == "first" and "only if no confirmation has come from them" in ask["text"]
    apply_form.agree(app, ask["text"])
    app = apply_form.fill_in(desk.co, app)
    with pytest.raises(Refused, match="hasn't been approved"):
        apply_form._send(desk.co, app["id"])     # the first yes was for the first try
    applications.approve(app, applications.digest(app))
    app = apply_form.send(desk.co, app["id"], code=lambda app: "AB12cd34")
    assert app["state"] == APPLIED and desk.filler.sent == 2 and applications.sent_today() == 2
    with pytest.raises(Refused, match="was sent"):
        applications.refuse_if_sent(app["id"])


def test_a_try_they_took_up_again_is_no_news(desk):
    app = _sent_without_a_code(desk, lambda app: "")
    assert notices.ended(app)["why"] == form_runner.WHY["no_code"]
    app = apply_form.start(desk.co, desk.row(), again=True)
    assert notices.ended(app) == {} and notices.about(app) == ("", "")


def test_every_try_that_wanted_a_code_is_asked_about(desk):
    _sent_without_a_code(desk, lambda app: "")
    for tries in (1, 2):
        app = apply_form.start(desk.co, desk.row(), again=True)
        assert len(app["tries"]) == tries and len(app["asks"]) == 1 and app["agreed"] == []
        app = _with_a_yes(desk, app, lambda app: "")
        assert app["state"] == BY_HAND and applications.sent_today() == tries + 1


def _with_a_yes(desk, app, code):
    for ask in app["asks"]:
        apply_form.agree(app, ask["text"])
    app = apply_form.fill_in(desk.co, app)
    applications.approve(app, applications.digest(app))
    apply_form.send(desk.co, app["id"], code=code)
    return applications.load(app["id"])


def test_a_site_whose_code_cannot_be_entered_is_tried_again_once(desk):
    """Its boxes are ones the form filler doesn't know, or it runs as an older service."""
    _sent_without_a_code(desk)                   # which may be from before codes could be entered
    app = _with_a_yes(desk, apply_form.start(desk.co, desk.row(), again=True), None)
    assert app["why"] == form_runner.WHY["code"] and not applications.wanted_a_code(app)
    with pytest.raises(Refused, match="isn't sent again"):
        apply_form.start(desk.co, desk.row(), again=True)


@pytest.mark.parametrize("then", ["enter", "ctrl-c", "a code", "none"])
@pytest.mark.parametrize("ends", ["unconfirmed", "applied", "sending"])
def test_a_terminal_left_at_its_question_cannot_undo_the_next_try(desk, then, ends):
    """They walked away from it, and carried on from their phone."""
    desk.filler(codes=1)
    app = desk.ready()
    applications.approve(app, applications.digest(app))
    kept = []

    def left_there(mine):
        run = desk.filler
        with applications.changing:              # its hold has run out by now, so the board says how it ended
            board = applications.load(app["id"])
            applications.save(board, BY_HAND, applications.CUT_OFF_WAITING)
        applications._threads.release()
        applications.release_process_lock(applications.DIR / applications.LOCK)
        try:
            again = apply_form.start(desk.co, desk.row(), again=True)
            run.codes, run.ends = 0, {"outcome": "unconfirmed", "why": "no_page"} if ends == "unconfirmed" else run.ends
            if ends == "sending":
                for ask in again["asks"]:
                    apply_form.agree(again, ask["text"])
                again = apply_form.fill_in(desk.co, again)
                applications.approve(again, applications.digest(again))
                applications.begin(again, 5)     # and it is on its way right now
            else:
                assert _with_a_yes(desk, again, None)["state"] == ends
        finally:
            applications._take_turn(1, lambda: None)
        kept.append((applications.folder(app["id"]) / applications.RECORD).read_bytes())
        if then == "ctrl-c":
            raise KeyboardInterrupt
        if then == "enter":
            raise Refused(apply_form.RATHER_BY_HAND)
        return "AB12cd34" if then == "a code" else ""
    with pytest.raises((Refused, KeyboardInterrupt)):
        apply_form.send(desk.co, app["id"], code=left_there)
    assert (applications.folder(app["id"]) / applications.RECORD).read_bytes() == kept[0]
    assert not any(said for said, _ in desk.filler.given)    # and the old one passed on no code


@pytest.mark.parametrize("how", [
    {"codes": 2}, {"codes": 0, "ends": {"outcome": "not_sent", "why": "wrong_code"}},
    {"codes": 1, "ends": {"outcome": "not_sent", "why": "code"}}, {"codes": 1, "ends": {"outcome": "not_sent", "why": "dead_code"}},
    *({"codes": 0, "ends": {"outcome": "not_sent", "why": why}} for why in ("check", "refused", "slow", "no_code")),
    {"codes": 0, "ends": {"outcome": "unconfirmed", "why": "no_page"}}, {"codes": 0}])
def test_nothing_else_goes_again_even_when_they_ask(desk, how):
    """Above all not once a code was given: the browser may have sent it twice, and the
    answer we heard was to the second."""
    codes = ["AB12cd34", ""]
    app = _sent_without_a_code(desk, lambda app: codes.pop(0), **how)
    before = (applications.folder(app["id"]) / applications.RECORD).read_bytes()
    with pytest.raises(Refused, match="isn't sent again|already Applied|as Applied"):
        apply_form.start(desk.co, desk.row(), again=True)
    assert desk.filler.modes()[-1] == "send"     # their form isn't even opened for it
    assert desk.filler.sent == 1 and applications.sent_at(app["id"]) and not applications.wanted_a_code(app)
    assert (applications.folder(app["id"]) / applications.RECORD).read_bytes() == before


def test_it_stays_shut_until_the_new_try_is_on_record(desk, monkeypatch):
    app = _sent_without_a_code(desk)
    run, record = desk.filler, applications.folder(app["id"]) / applications.RECORD
    before = record.read_bytes()
    run.on_read = {"outcome": "not_sent", "why": "slow"}
    with pytest.raises(Refused):
        apply_form.start(desk.co, desk.row(), again=True)
    run.on_read = None
    monkeypatch.setattr(applications, "_write", lambda *a: (_ for _ in ()).throw(OSError("full")))
    stale = applications.load(app["id"])
    stale["rev"] -= 1
    applications.let_go(stale)
    with pytest.raises(Refused, match="another window"):
        applications.save(stale, OPEN)
    assert record.read_bytes() == before and applications.sent_at(app["id"])
    # And when it can't be written after all, it is known to have been tried, and can be asked for again.
    with pytest.raises(OSError):
        apply_form.start(desk.co, desk.row(), again=True)
    assert record.read_bytes() == before and applications.sent_today() == 1
    monkeypatch.undo()


def test_one_whose_record_was_cut_off_as_it_was_let_go_can_be_started(desk):
    app = _sent_without_a_code(desk)
    (applications.folder(app["id"]) / applications.SENT).unlink()
    assert applications.sent_today() == 1
    app = apply_form.start(desk.co, desk.row(), again=True)
    assert app["state"] == OPEN and len(app["tries"]) == 1 and "sent_at" not in app and applications.sent_today() == 1


def test_a_form_that_has_closed_since_is_by_hand_for_that(desk):
    _sent_without_a_code(desk)
    desk.filler.on_read = {"outcome": "not_sent", "why": "closed"}
    app = apply_form.start(desk.co, desk.row(), again=True)
    assert (app["state"], app["why"]) == (BY_HAND, form_runner.WHY["closed"])


def _told(desk, capsys):
    capsys.readouterr()
    assert apply_form._said(applications.everything()[0]) == 1
    return capsys.readouterr().out


def test_again_at_the_keyboard(desk, capsys):
    _sent_without_a_code(desk)
    assert "try it again, with a new code" in _told(desk, capsys)
    with pytest.raises(Refused, match="Left as it was"):
        desk.type_in("")
    applications.stop()
    with pytest.raises(Refused, match="stopped"):
        desk.type_in()                           # before they are asked
    applications.resume()
    desk.board(("Globex", "Data Engineer", FORM, "Applied"))
    with pytest.raises(Refused, match="as Applied"):
        desk.type_in()
    desk.board(("Globex", "Data Engineer", FORM, "Evaluated"))
    asked = desk.type_in("again", "yes", "send", "AB12cd34")
    assert 'Type "again"' in asked[0] and "turned this application away" in capsys.readouterr().out
    assert applications.everything()[0]["state"] == APPLIED and desk.filler.sent == 2


def test_it_waits_no_longer_than_we_say(desk):
    """Whatever the form filler, which has been showing a stranger's page, says about it."""
    desk.filler(codes=1).seconds = 10**9
    app = desk.ready()
    applications.approve(app, applications.digest(app))
    left = []

    def code(app):
        left.append(datetime.fromisoformat(app["code"]["until"]) - datetime.now().astimezone())
        return ""
    apply_form.send(desk.co, app["id"], code=code)
    assert left[0].total_seconds() <= form_runner.CODE_SECONDS < applications._LOCK_AGE     # which nobody may take from it


def test_cut_off_after_the_code_it_may_have_arrived(desk, monkeypatch):
    run = desk.filler(codes=1)
    app = desk.ready()
    applications.approve(app, applications.digest(app))

    def dies(app, mode, **how):
        run(app, mode, **how)
        raise KeyboardInterrupt
    monkeypatch.setattr(apply_form, "_run", dies)
    with pytest.raises(KeyboardInterrupt):
        apply_form.send(desk.co, app["id"], code=lambda app: "AB12cd34")
    assert applications.load(app["id"])["state"] == UNCONFIRMED


def test_a_record_that_is_being_read_can_be_saved(desk, monkeypatch):
    """The board looks at it all the time while it is sent, and Windows, whose rule this
    is, won't replace a file that is open."""
    desk.filler()
    app, saved, reading = desk.ready(), threading.Event(), []
    replace, read_text = applications.os.replace, Path.read_text

    def read(path, **how):
        reading.append(path)
        try:
            time.sleep(0.001)
            return read_text(path, **how)
        finally:
            reading.remove(path)

    def refused(new, path):
        if path in reading:
            raise PermissionError
        replace(new, path)
    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(applications.os, "replace", refused)

    def look():
        while not saved.is_set():
            applications.load(app["id"])
    readers = [threading.Thread(target=look) for _ in range(3)]
    for reader in readers:
        reader.start()
    try:
        for n in range(40):
            app["n"] = n
            applications.save(app)
    finally:
        saved.set()
        for reader in readers:
            reader.join()
    path = applications.folder(app["id"]) / applications.RECORD
    reading.append(path)                         # by another program, a terminal's say, for a moment
    threading.Timer(0.1, reading.clear).start()
    app["n"] = "last"
    applications.save(app)
    assert applications.load(app["id"])["n"] == "last"


def test_a_board_that_went_down_while_it_waited(desk):
    desk.filler()
    app = desk.ready()
    applications.approve(app, applications.digest(app))
    applications.begin(app, 5)
    applications.save(app, CODE)
    applications.settle()
    app = applications.load(app["id"])
    assert (app["state"], app["why"]) == (BY_HAND, applications.CUT_OFF_WAITING)


def test_no_answer_from_the_employer(desk):
    desk.filler(ends={"outcome": "unconfirmed", "why": "no_answer"})
    app = desk.send(desk.ready())
    assert app["state"] == UNCONFIRMED and desk.row()["status"] == "Evaluated"


@pytest.mark.parametrize("does", [{"page": "Hm"}, {"outcome": "queued"}])
def test_how_it_ended_in_words_nobody_knows_is_no_proof_it_was_not_sent(desk, does):
    desk.filler(ends=does)
    app = desk.send(desk.ready())
    assert app["state"] == UNCONFIRMED and desk.row()["status"] == "Evaluated"


@pytest.mark.parametrize("damage", ["{", '{"id": "greenhouse-6", "state": "ready"}'])
def test_a_record_that_cannot_be_read_stops_all_sending(desk, monkeypatch, damage):
    desk.filler()
    app = desk.ready()
    (applications.DIR / "greenhouse-5").mkdir()
    (applications.DIR / "greenhouse-5" / "application.json").write_text(damage, encoding="utf-8")
    with pytest.raises(Refused, match="greenhouse-5") as said:
        desk.send(app)
    assert "Ask whoever" not in str(said.value)
    monkeypatch.setenv("UI_REMOTE_OWNER", "pat")
    with pytest.raises(Refused, match="Ask whoever runs this server"):
        applications.everything()


def test_starting_over_keeps_the_record(desk):
    desk.filler()
    desk.send(desk.ready())
    kept = desk.tmp / "output" / "applications"
    kept.parent.mkdir()
    applications.DIR.rename(kept)
    reset.reset_job_search(desk.co, desk.tmp, desk.tmp / ".ui-cache", desk.tmp / "backup")
    assert (kept / "greenhouse-77" / "application.json").exists()


def test_only_one_at_a_time(desk):
    with applications.one_at_a_time():
        with pytest.raises(Refused, match="Another application"):
            with applications.one_at_a_time():
                pass
    with applications.one_at_a_time():
        pass


# ── the yes is to what was shown ─────────────────────────────────────────────

def test_the_last_step_checks_the_yes_itself(desk):
    desk.filler()
    app = desk.ready()
    for changed in ({}, {"state": "approved"}, {"state": "approved", "approved": "of something else"}):
        with pytest.raises(Refused, match="hasn't been approved"):
            applications.begin({**app, **changed}, 5)
    assert applications.sent_at(app["id"]) == ""


@pytest.mark.parametrize("change", ["answers", "blank", "seen", "agreed", "file"])
def test_nothing_changes_under_an_approval(desk, change):
    filler = desk.filler()
    app = desk.ready()
    shown = applications.digest(app)
    applications.approve(app, shown)
    if change == "file":
        (applications.folder(app["id"]) / app["files"]["resume"]["path"]).write_bytes(b"another")
    else:
        app[change] = {"answers": {}, "blank": ["email"], "seen": "v9", "agreed": ["x"]}[change]
        applications.save(app)
        with pytest.raises(Refused, match="changed since"):
            applications.approve(app, shown)
    with pytest.raises(Refused):
        apply_form.send(desk.co, app["id"])
    assert filler.sent == 0


def test_what_was_approved_is_what_goes_even_when_the_kit_has_moved_on(desk, capsys):
    filler = desk.filler(NAME, WHY)
    app = desk.ready()
    _answer(desk, app, "Why Globex?", "As approved.")
    app = desk.ready()
    form_answers.save(apply_form.job_for_row(desk.row()), _items(desk, app)["Why Globex?"], "Something newer.")
    apply_form._show(app, list(_items(desk, app).values()))
    assert "As approved." in capsys.readouterr().out
    desk.send(app)
    assert filler.runs[-1][1]["answers"]["question_1"] == {"text": "As approved."}


# ── self-identification ──────────────────────────────────────────────────────

def test_an_optional_block_is_left_blank_and_said(desk, capsys):
    filler = desk.filler(NAME, GENDER)
    desk.type_in("")
    assert filler.runs[-1][1]["blank"] == ["gender"]
    shown = capsys.readouterr().out
    assert "Left blank: Gender (2)" in shown and "apply_form answers" in shown


def test_a_required_one_is_the_persons_unless_they_saved_an_answer(desk, capsys):
    asked = {**GENDER, "required": True}
    filler = desk.filler(NAME, asked)
    app = desk.ready()
    assert app["state"] == BY_HAND and "Gender" in app["why"] and app["only_self_id"]
    answers = iter(["what?", "3"])
    assert apply_form.save_self_id(desk.co, "1", lambda _: next(answers)) == 0
    assert "never shown to an AI" in capsys.readouterr().out and desk.built == 1
    assert desk.ready()["answers"]["gender"] == {"pick": ["Decline to self-identify"]}
    # Another form's choices may not have it.
    filler.questions = [NAME, {**asked, "options": ["F", "M"]}]
    assert desk.ready()["state"] == BY_HAND


def test_a_saved_answer_can_be_taken_back(desk):
    desk.filler(NAME, GENDER)
    apply_form.save_self_id(desk.co, "1", lambda _: "1")
    assert desk.ready()["answers"]["gender"] == {"pick": ["Female"]}
    apply_form.save_self_id(desk.co, "1", lambda _: "")
    assert desk.ready()["blank"] == ["gender"]


def test_self_identification_is_read_here_and_nowhere_else():
    """No prompt can hold what no other module opens."""
    pipeline = Path(apply_form.__file__).parent
    named = [p.relative_to(pipeline).as_posix() for p in pipeline.rglob("*.py")
             if re.search(r"self-identification\.json|applications\.SELF_ID|applications import[^\n]*SELF_ID", p.read_text(encoding="utf-8"))]
    assert sorted(named) == ["applications.py", "apply_form.py"]


# ── the answers ──────────────────────────────────────────────────────────────

def test_a_draft_waits_for_a_yes_and_is_then_kept(desk, monkeypatch):
    job = apply_form.job_for_row(desk.row())
    tool = q("question_2", "Which language do you know best?")
    folder = kit_files.kit_dir(desk.co, job.url, job.role)
    folder.mkdir(parents=True)
    (folder / kit_files.QUESTIONS_JSON).write_text(json.dumps({"role": job.role, "questions": [
        {"id": "x", "label": tool["label"], "hint": "", "kind": "text", "options": [], "required": True, "by": "draft",
         "answer": "Python.", "basis": "Python for three years"}]}), encoding="utf-8")
    filler = desk.filler(NAME, tool)
    app = desk.ready()
    assert app["state"] == OPEN and _items(desk, app)[tool["label"]]["state"] == apply_form.DRAFT
    desk.type_in("", "send")                     # Enter takes the draft
    assert filler.runs[-1][1]["answers"]["question_2"] == {"text": "Python."}
    assert json.loads(form_answers._approved_path().read_text())["answers"][0]["answer"] == "Python."


def test_what_a_form_asks_once_the_rest_is_answered(desk):
    race = q("race", "Please identify your race", "list", required=False, options=["A", "B"])
    say = q("question_1-freeform", "Please specify:")
    filler = desk.filler(NAME, q("question_1", "How do you like to work?", "list", options=["Remote", "Other"]), more=[race, say])
    app = desk.ready()
    _answer(desk, app, "How do you like to work?", "Other")
    app = desk.ready()
    assert app["state"] == OPEN and _items(desk, app)["Please specify:"]["after"] == "How do you like to work?"
    _answer(desk, app, "Please specify:", "Near a window.")
    app = desk.ready()                           # a form read again starts without them
    assert app["state"] == READY and app["blank"] == ["race"] and app["added"] == [race, say]
    desk.send(app)
    assert filler.runs[-1][1]["added"] == [race, say]


def test_contact_details_country_and_city_are_known(desk):
    desk.filler(q("country", "Country", "list", options=["United States +1", "Canada +1"]), q("phone", "Phone"),
                q("candidate-location", "Location (City)", "list", lookup=True))
    answers = desk.ready()["answers"]
    assert answers["country"] == {"pick": ["United States +1"]} and answers["phone"] == {"text": "214 555 0100"}
    assert answers["candidate-location"]["find"] == "Dallas, Texas"        # its list hides what hasn't this in it
    assert {"Dallas, Texas, United States", "Dallas, TX, USA"} <= set(answers["candidate-location"]["accept"])


@pytest.mark.parametrize("city, state, country, find", [
    ("springfield", "il", "USA", "Springfield, Illinois"), ("St Louis", "Missouri", "United States", "St. Louis, Missouri"),
    ("New York City", "NY", "US", "New York, New York"), ("Toronto", "ON", "Canada", "Toronto, Ontario"), ("Xyzzyville", "TX", "US", "Xyzzyville, Texas")])
def test_a_town_is_looked_for_as_a_form_writes_it(desk, city, state, country, find):
    (desk.co / "config" / "profile.yml").write_text(f"location: {{city: {city}, state: '{state}', country: {country}}}\n", encoding="utf-8")
    got = apply_form._city(desk.co)
    assert got["find"] == find and any(shown.startswith(find + ", ") for shown in got["accept"])


def test_an_answer_the_box_is_too_short_for(desk):
    desk.filler(NAME, {**WHY, "max": 10})
    app = desk.ready()
    with pytest.raises(Refused, match="takes 10 characters"):
        _answer(desk, app, "Why Globex?", "Far too long for that.")
    form_answers.save(apply_form.job_for_row(desk.row()), _items(desk, app)["Why Globex?"], "Far too long for that.")
    assert desk.ready()["state"] == OPEN


def test_a_form_on_the_employers_own_site(desk, monkeypatch):
    asked = []
    monkeypatch.setattr(form_answers, "_get_json", lambda url: asked.append(url) or {"id": 77})
    desk.board(("Globex", "Data Engineer", "https://www.globex.example/careers?gh_jid=77", "Evaluated"))
    desk.filler()
    assert desk.ready()["url"] == FORM and "boards-api.greenhouse.io" in asked[0]


def test_a_role_found_on_a_job_board_is_looked_up_at_its_employer(desk, monkeypatch):
    found = employer_posting.Posting(employer_posting.CONFIRMED, url=FORM, checked="2026-12-01T00:00:00+00:00")
    monkeypatch.setattr(employer_posting, "find", lambda co, jobs, areas, **_: employer_posting._save(co, jobs[0], found))
    monkeypatch.setattr(apply_kit, "_look_up_employer", LOOK_UP)
    desk.board(("Globex", "Data Engineer", "https://www.linkedin.com/jobs/view/4012345678", "Evaluated"))
    desk.filler()
    assert desk.send(desk.ready())["url"] == FORM and desk.row()["status"] == "Applied"


@pytest.mark.parametrize("url", ["https://www.linkedin.com/jobs/view/4012345678", "https://jobs.lever.co/globex/1"])
def test_a_role_with_no_form_it_knows(desk, url):
    filler = desk.filler()
    desk.board(("Globex", "Data Engineer", url, "Evaluated"))
    with pytest.raises(Refused, match="apply kit"):
        desk.ready()
    assert filler.runs == [] and applications.everything() == []


SENDING_MEANS = [
    "When you apply, you consent to the processing of your data.", "Submitting this application means you accept our arbitration agreement.",
    "Submission of this application constitutes consent to receive text messages.", "If you apply, you agree to be contacted by SMS.",
    "Upon submission you authorize Globex to contact your references.", "Applicants agree to a background check.",
    "Your application is your acceptance of our terms.", "By applying, you waive any right to a jury trial.",
    "By submitting this application, you give your permission for Globex to process your personal data.",
    "Applicants are bound by the Globex Mutual Arbitration Agreement.", "By applying you declare that everything you have written is true.",
    "By submitting your application you represent that it is complete.",
    "By continuing you agree to our Terms of Use.", "By providing your phone number, you opt in to receive text messages from Globex.",
    "When you submit this application, you give Globex permission to keep it for five years.",
    "Submitting an application gives Globex permission to run a background check.",
    "Submitting an application gives Globex, Inc. permission to run a background check.",
    "Submitting an application grants Globex Inc. and its affiliates the right to contact your references.",
    "By applying, you give Globex, Inc. permission to process your data.", "By applying, you permit Globex to run a credit check.",
    "By submitting this application, you allow Globex to contact your previous employers.",
    "By applying, you release Globex from any liability for checking your references.",
    "By entering your phone number, you agree to receive texts from Globex."]


@pytest.mark.parametrize("words,said", [
    (["Name* By submitting you agree to the Globex Inc. Privacy Policy. Submit", "", ""],
     ["By submitting you agree to the Globex Inc. Privacy Policy."]),
    (["Name* I agree to the notice. Submit", "", ""], []),                   # a question's own words
    (["Name Submit", "", "You understand data. Work by applying rigor. We use AI tools."], []),
    (["Name Submit", "", "Great team.\nBy applying, the candidate consents to checks."], ["By applying, the candidate consents to checks."]),
    (["Name\nDisabilities include, but are not limited to: " + "a made-up condition, " * 80, "", ""], []),
    ([line := "Disabilities include, but are not limited to: " + "a made-up condition, " * 80 + "and I agree to the terms of Globex", "", ""], [line]),
    ([line := "Our story: " + "we move data, " * 80 + "every day", "", ""], [line]),                     # too long to be sure
    *[(["Name Submit", "", f"Great team. {line} Come and see."], [line]) for line in SENDING_MEANS],
    *[([f"Name. {line} Submit", "", ""], [line]) for line in SENDING_MEANS],
    (["Name Submit", "", "Agree the outcome, and confirm a custom application is the right answer. We consent to nothing. Candidates get an "
      "equal chance. You are authorized to work in the United States. Submit your application today."], []),
    (["Name Submit", "", "We give customers the right to choose. You will represent the team. Applicants come from every field, and nobody who applies "
      "is bound to move. Opt in to our values."], []),
])
def test_what_sending_agrees_to(words, said):
    assert apply_form.statements(words, [q("n", "Name"), q("a", "", "choice", options=["I agree to the notice."])]) == said


@pytest.mark.parametrize("label,theirs", [
    ("Resume", True), ("Résumé/CV", True), ("Upload your CV", True), ("Please attach your most recent resume (PDF)", True), ("Curriculum Vitae", True),
    ("Candidate Resume", True), ("1. Resume", True), ("PDF of your resume", True), ("Please upload your up-to-date resume", True),
    ("Please attach a writing sample, separate from your resume", False), ("Portfolio (not your resume)", False),
    ("References (if not listed on resume)", False), ("Resume and transcript", False), ("Resume / Portfolio (one PDF)", False),
    ("CV and list of publications", False), ("Please upload your resume and a writing sample", False)])
def test_the_resume_goes_only_where_it_is_asked_for(desk, label, theirs):
    desk.filler(NAME, RESUME, q("question_9", label, "file"))
    app = desk.ready()
    assert app["state"] == (READY if theirs else BY_HAND)
    assert (app["answers"].get("question_9") == {"file": "resume"}) is theirs


# ── talking to the form filler ───────────────────────────────────────────────

@pytest.fixture(params=["our own process", "a service"])
def runs(request, monkeypatch):
    """Has the form filler be this command: started by us, or the way systemd starts it,
    on a socket, with each connection as its input and output."""
    if request.param == "our own process":
        yield lambda *command: monkeypatch.setattr(apply_form, "RUNNER", command)
        return
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("no unix sockets here")
    monkeypatch.setattr(apply_form, "_Child", lambda: pytest.fail("one of our own was started"))
    with tempfile.TemporaryDirectory(dir="/tmp") as folder, socket.socket(socket.AF_UNIX) as at:
        at.bind(f"{folder}/s")
        at.listen()
        started, command = [], []

        def serve():
            with contextlib.suppress(OSError):
                while True:
                    each, _ = at.accept()
                    started.append(subprocess.Popen(command, stdin=each, stdout=each, cwd=practice_employer.ROOT))
                    each.close()
        threading.Thread(target=serve, daemon=True).start()

        def use(*given):
            command[:] = given
            monkeypatch.setenv(form_runner.SOCKET_ENV, f"{folder}/s")
        yield use
        for process in started:
            process.kill()
            process.wait()


STUB = """import sys, json
print(json.dumps({"event": "hello", "protocol": 1}), flush=True)
job = json.loads(sys.stdin.readline())
print(json.dumps({"event": "form", "mode": job["mode"]}), flush=True)
%s
"""


@pytest.mark.parametrize("does,ready,done", [
    ('print(json.dumps({"event": "done", "outcome": "read"}))', None, ("read", None)),
    ("", None, ("not_sent", "broke")),
    ('print("not json")', None, ("not_sent", "broke")),
    ('print(json.dumps({"event": "ready"}), flush=True); assert sys.stdin.readline() == "go\\n"', lambda e: None, ("unconfirmed", "broke")),
    ('print(json.dumps({"event": "ready"}), flush=True); print(json.dumps({"event": "done", "outcome": sys.stdin.readline().strip()}))',
     lambda e: None, ("go", None)),
    # It gave up while the yes was being checked, so it is certain that nothing was sent.
    ('print(json.dumps({"event": "ready"})); print(json.dumps({"event": "done", "outcome": "not_sent", "why": "no_go"}), flush=True)',
     lambda e: time.sleep(0.5), ("not_sent", "no_go")),
    ('print("[" * 200)', None, ("not_sent", "broke")),
    ('print(json.dumps({"event": "form", "x": "x" * 5000})); print(json.dumps({"event": "done", "outcome": "read"}))', None, ("not_sent", "broke")),
    ('[print(json.dumps({"event": "held", "x": "x" * 1500})) for _ in range(9)]; print(json.dumps({"event": "done", "outcome": "read"}))',
     None, ("not_sent", "broke")),
    ('print(json.dumps({"event": "noise"})); print(json.dumps({"event": "done", "outcome": "read"}))', None, ("read", None)),
])
def test_what_a_run_says(runs, monkeypatch, does, ready, done):
    monkeypatch.setattr(apply_form, "LINE_LIMIT", 2000)
    monkeypatch.setattr(apply_form, "RUN_LIMIT", 9000)
    runs(sys.executable, "-c", STUB % does)
    events = apply_form._run({"url": FORM}, "send", ready=ready, answers={})
    assert "noise" not in events and (events["done"]["outcome"], events["done"].get("why")) == done


@pytest.mark.parametrize("says,refused", [
    ("", "didn't answer, so nothing"),
    ('print(json.dumps({"event": "hello", "protocol": 2}))', "one of the two needs an update"),
    ('print(json.dumps({"event": "done", "outcome": "confirmed"}))', "didn't answer, so nothing"),
    ("time.sleep(60)", "didn't answer, so nothing")])
def test_no_answers_go_to_one_it_cant_talk_to(runs, monkeypatch, tmp_path, says, refused):
    heard = tmp_path / "heard"
    monkeypatch.setattr(apply_form, "HELLO_SECONDS", 3)
    runs(sys.executable, "-c", f"import json, sys, time\n{says}\nsys.stdout.flush()\nopen({str(heard)!r}, 'w').write(sys.stdin.read())")
    with pytest.raises(Refused, match=refused):
        apply_form._run({"url": FORM}, "read")
    time.sleep(0.3)
    assert not heard.exists() or heard.read_text() == ""


SAY = 'print(json.dumps({"event": "%s", "n": %d}), flush=True); '
HEAR = 'heard.append(sys.stdin.readline().strip()); '


@pytest.mark.parametrize("does,codes,heard,done", [
    (SAY % ("ready", 0) + HEAR + SAY % ("code", 1) + HEAR + SAY % ("code", 2) + HEAR, ["one", "two"], ["go", "one", "two"], "unconfirmed"),
    (SAY % ("ready", 0) + HEAR + SAY % ("code", 1) + HEAR, [""], ["go", ""], "not_sent"),       # none, and hung up on
    (SAY % ("ready", 0) + HEAR + SAY % ("code", 1) + "import time; time.sleep(2); ", ["one"], ["go"], "unconfirmed"),
    (SAY % ("code", 1) + SAY % ("ready", 0) + HEAR, [], ["go"], "unconfirmed"),       # nothing was refused yet
])
def test_a_code_is_given_only_when_it_is_asked_for(runs, tmp_path, does, codes, heard, done):
    """And until it is, a run that dies has certainly sent nothing."""
    at, left = tmp_path / "heard", list(codes)
    runs(sys.executable, "-c", STUB % f"heard = []; {does}open({str(at)!r}, 'w').write(json.dumps(heard))")
    events = apply_form._run({"url": FORM}, "send", ready=lambda e: None, code=lambda e: left.pop(0), answers={})
    assert events["done"] == {"outcome": done, "why": "broke"} and left == []
    assert json.loads(at.read_text()) == heard


def test_dying_while_it_waits_for_the_code_is_no_maybe(runs):
    runs(sys.executable, "-c", STUB % (SAY % ("ready", 0) + "sys.stdin.readline(); " + SAY % ("code", 1)))

    def code(event):
        time.sleep(0.5)
        raise Refused("no")
    with pytest.raises(Refused, match="no"):
        apply_form._run({"url": FORM}, "send", ready=lambda e: None, code=code, answers={})


def test_a_code_nobody_was_there_to_take_sent_nothing(runs):
    """The form filler had died while the person looked for their email."""
    runs(sys.executable, "-c", STUB % (SAY % ("ready", 0) + "sys.stdin.readline(); " + SAY % ("code", 1)))
    events = apply_form._run({"url": FORM}, "send", ready=lambda e: None, code=lambda e: time.sleep(1.5) or "one", answers={})
    assert events["done"] == {"outcome": "not_sent", "why": "broke"}


def test_waiting_for_the_code_is_not_hanging(runs, monkeypatch):
    monkeypatch.setattr(form_runner, "MAX_SECONDS", -59)
    monkeypatch.setattr(form_runner, "CODE_SECONDS", 30)
    runs(sys.executable, "-c", STUB % (SAY % ("ready", 0) + "sys.stdin.readline(); " + SAY % ("code", 1) + "sys.stdin.readline(); "
                                       'print(json.dumps({"event": "done", "outcome": "confirmed"}))'))
    assert apply_form._run({"url": FORM}, "send", ready=lambda e: None, code=lambda e: time.sleep(2) or "one",
                           answers={})["done"]["outcome"] == "confirmed"


def test_what_no_reader_can_take_apart_is_no_answer_either(runs):
    runs(sys.executable, "-c", STUB % 'print("[" * 200000)')
    assert apply_form._run({"url": FORM}, "read")["done"]["why"] == "broke"


def test_go_is_said_once(runs, tmp_path):
    asked, heard = [], tmp_path / "heard"
    runs(sys.executable, "-c", STUB % ('[print(json.dumps({"event": "ready"}), flush=True) for _ in range(2)]; open(%r, "w").write(sys.stdin.read())\n'
                                       'print(json.dumps({"event": "done", "outcome": "confirmed"}))' % str(heard)))
    assert apply_form._run({"url": FORM}, "send", ready=asked.append)["done"]["outcome"] == "confirmed"
    assert len(asked) == 1 and heard.read_text() == "go\n"


def test_a_run_that_hangs_is_given_up(runs, monkeypatch):
    monkeypatch.setattr(form_runner, "MAX_SECONDS", -59)
    runs(sys.executable, "-c", STUB % "import time; time.sleep(60)")
    began = time.monotonic()
    assert apply_form._run({"url": FORM}, "read")["done"]["why"] == "broke" and time.monotonic() - began < 20


def test_a_job_it_refuses_unread_still_says_why(runs):
    """A résumé too large for it, say."""
    runs(sys.executable, "-c", "import json; print(json.dumps({'event': 'hello', 'protocol': 1}));"
                               "print(json.dumps({'event': 'done', 'outcome': 'not_sent', 'why': 'bad_job'}), flush=True)")
    assert apply_form._run({"url": FORM}, "send", answers={"q": {"text": "x" * 3_000_000}})["done"]["why"] == "bad_job"


@pytest.mark.filterwarnings("ignore:.*found in sys.modules")
def test_the_command_reads_a_boards_env_file_as_the_board_does(desk, monkeypatch, capsys):
    """Which on an owner's board leaves out where the form filler is: that file is the person's."""
    read = []
    monkeypatch.setattr("pipeline.hosted.load_board_dotenv", read.append)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: pytest.fail("the whole file was read"))
    monkeypatch.setattr(sys, "argv", ["apply_form", "list"])
    with pytest.raises(SystemExit) as ended:
        runpy.run_module("pipeline.apply_form", run_name="__main__")
    assert not ended.value.code and read == [apply_form.ROOT]


def test_a_service_that_isnt_there(monkeypatch, tmp_path):
    monkeypatch.setenv(form_runner.SOCKET_ENV, str(tmp_path / "gone"))
    with pytest.raises(Refused, match="didn't answer, so nothing was filled in or sent"):
        apply_form._run({"url": FORM}, "read")


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no unix sockets here")
def test_a_service_whose_queue_is_full(monkeypatch):
    monkeypatch.setattr(apply_form, "HELLO_SECONDS", 1)
    with tempfile.TemporaryDirectory(dir="/tmp") as folder, socket.socket(socket.AF_UNIX) as at, socket.socket(socket.AF_UNIX) as other:
        at.bind(f"{folder}/s")
        at.listen(0)
        other.connect(f"{folder}/s")
        monkeypatch.setenv(form_runner.SOCKET_ENV, f"{folder}/s")
        with pytest.raises(Refused, match="didn't answer"):
            apply_form._run({"url": FORM}, "read")


def test_no_unix_sockets_here(monkeypatch, tmp_path):
    monkeypatch.delattr(socket, "AF_UNIX", raising=False)
    monkeypatch.setenv(form_runner.SOCKET_ENV, str(tmp_path / "s"))
    with pytest.raises(Refused, match="didn't answer"):
        apply_form._run({"url": FORM}, "read")


def test_a_refusal_at_the_last_moment_never_says_go(runs, tmp_path):
    heard = tmp_path / "heard"
    runs(sys.executable, "-c", STUB % (
        'print(json.dumps({"event": "ready"}), flush=True); open(%r, "w").write(repr(sys.stdin.read()))' % str(heard)))

    def ready(event):
        raise Refused("no")
    with pytest.raises(Refused):
        apply_form._run({"url": FORM}, "send", ready=ready, answers={})
    until = time.monotonic() + 10
    while not (heard.exists() and heard.read_text()) and time.monotonic() < until:
        time.sleep(0.05)
    assert heard.read_text() == "''"


# ── all of it, in a browser ──────────────────────────────────────────────────

@pytest.fixture
def real(desk, practice, runs, monkeypatch):  # noqa: F811
    """The desk with the made-up employer as the one hiring system there is."""
    for name, value in practice_employer.BROWSER_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(form_runner, "SITES", (practice.site,))
    runs(sys.executable, practice_employer.__file__, str(practice.port), "10")
    profile = desk.co / "config" / "profile.yml"
    profile.write_text(profile.read_text().replace("Dallas", "Springfield").replace("TX", "IL"), encoding="utf-8")

    def job(**how) -> str:
        url = practice.job(check="hidden", **how)
        desk.board(("Globex", "Data Engineer", url, "Evaluated"))
        return url
    return SimpleNamespace(**vars(desk), job=job, practice=practice)


ANSWERS = ("1", "1")                             # authorized to work here, and the box to tick


def test_a_town_the_form_does_not_list_is_named(real):
    profile = real.co / "config" / "profile.yml"
    profile.write_text(profile.read_text().replace("Springfield", "Shelbyville"), encoding="utf-8")
    url = real.job(small_print="By applying you agree to the Globex terms.")
    real.type_in("yes", *ANSWERS, "9", "Because it moves data.", "send")
    [app] = applications.everything()
    assert app["state"] == OPEN and real.practice.applications(url) == []
    assert app["why"].startswith(form_runner.WHY["no_option"] + " (Location (City)) It looked for “Shelbyville, Illinois”.")


def test_the_whole_of_it(real, capsys):
    url = real.job(small_print="By applying you agree to the Globex terms.")
    real.type_in("yes", *ANSWERS, "9", "Because it moves data.", "send")
    [sent] = real.practice.applications(url)
    assert sent["answers"]["first_name"] == "Pat" and sent["answers"]["candidate-location"] == ["Springfield, Illinois, United States"]
    assert sent["answers"]["question_3"] == "Because it moves data." and sent["robot"] is True
    assert real.row()["status"] == "Applied" and "Sent." in capsys.readouterr().out
    data.save_status_overrides({})               # somebody drags it back to Evaluated
    with pytest.raises(Refused, match="was sent"):
        real.type_in()
    assert len(real.practice.applications(url)) == 1


def test_the_employer_changes_the_form_after_the_yes(real):
    url = real.job()
    real.type_in(*ANSWERS, "")
    assert real.practice.applications(url) == []
    app = applications.load("practice-1000")
    applications.approve(app, applications.digest(app))
    real.practice.jobs["1000"]["posting"] += " Weekend work is required."
    app = apply_form.send(real.co, app["id"])
    assert (app["state"], app["why"]) == (OPEN, form_runner.WHY["changed"]) and real.practice.applications(url) == []


@pytest.mark.parametrize("says,arrived", [({"check": "pressed"}, 0), ({"code": "AB12cd34"}, 1)])
def test_a_check_at_the_button_or_a_code_they_would_rather_not_enter(real, says, arrived):
    url = real.job()
    real.practice.jobs["1000"].update(says)
    with contextlib.suppress(Refused):
        real.type_in(*ANSWERS, "send", *[""] * arrived)
    [app] = applications.everything()
    assert app["state"] == BY_HAND and real.row()["status"] == "Evaluated"
    assert len(real.practice.applications(url)) == arrived


def test_one_that_goes_by_itself(real, monkeypatch):
    """With the person's own résumé, and stopped by the last look before anything has left."""
    own = real.tmp / "own.pdf"
    own.write_bytes(b"%PDF Pat's own")
    monkeypatch.setenv("RESUME_PATH", str(own))
    url = real.job(questions=practice_employer.QUESTIONS[:6], place="Springfield, IL")
    real.settings.write_text("searches:\n  - {name: anywhere, location: United States}\n" + real.settings.read_text(encoding="utf-8"), encoding="utf-8")
    (real.co / "reports").mkdir(exist_ok=True)
    (real.co / "reports" / "1-x.md").write_text(
        '# Evaluation\n\n## Machine Summary\n```yaml\nfinal_decision: "Apply"\nhard_stops: []\n```\n', encoding="utf-8")
    since = applications.set_auto({"on": True, "hold_minutes": 0, "min_score": 4, "hours": [0, 24]})["since"]
    app = apply_form.read_form(real.co, real.row())
    assert apply_form.needs_nobody(real.co, real.row(), app)
    app = apply_form.fill_in(real.co, apply_form.for_auto(real.co, real.row(), app, since))
    assert app["state"] == READY
    auto_apply.say_yes(real.co, app["id"])

    def no(co, app):
        applications.set_auto({"per_day": 0})
        auto_apply.refuse(co, app)
    with pytest.raises(Refused, match="the most in a day is 0"):
        apply_form.send(real.co, app["id"], last_look=no)
    assert real.practice.applications(url) == [] and applications.load(app["id"])["state"] == READY
    applications.set_auto({"per_day": 1})
    auto_apply.say_yes(real.co, app["id"])
    assert apply_form.send(real.co, app["id"], last_look=auto_apply.refuse)["state"] == APPLIED
    assert len(real.practice.applications(url)) == 1 and real.row()["status"] == "Applied"


def test_a_code_by_email_and_all(real):
    url = real.job()
    real.practice.jobs["1000"]["code"] = "AB12cd34"
    real.type_in(*ANSWERS, "send", "XX12cd34", "AB12cd34")
    assert [a.get("security_code") for a in real.practice.applications(url)] == [None, "XX12cd34", "AB12cd34"]
    assert real.practice.taken == ["1000"] and real.row()["status"] == "Applied"


def test_saving_one_self_identification_answer_forgets_no_other(desk):
    """The one they have doesn't fit this form's choices, so the card showed it as blank."""
    applications._write(applications.DIR / applications.SELF_ID, {"answers": [{"question": "Gender", "after": "", "answer": "Female"}]})
    form = q("gender", "Gender", kind="choice", options=["Woman", "Man"], required=False), q(
        "veteran", "Veteran status", kind="choice", options=["No", "Yes"], required=False)
    desk.filler(NAME, *form)
    app = desk.ready()
    items = apply_form.sort_out(desk.co, apply_form.job_for_row(desk.row()), app)
    apply_form.keep_self_id(app, items, {"gender": "", "veteran": "No"})
    assert {a["question"]: a["answer"] for a in apply_form._self_id()[0]} == {"Gender": "Female", "Veteran status": "No"}
    items = apply_form.sort_out(desk.co, apply_form.job_for_row(desk.row()), app)
    apply_form.keep_self_id(applications.load(app["id"]), items, {"veteran": ""})      # shown, and cleared
    assert [a["question"] for a in apply_form._self_id()[0]] == ["Gender"]


def test_a_posting_that_has_closed_is_not_said_to_want_only_self_identification(desk):
    filler = desk.filler(NAME, {**GENDER, "required": True})
    assert desk.ready()["only_self_id"]
    filler.on_read = {"outcome": "not_sent", "why": "closed"}
    app = desk.ready()
    assert app["state"] == BY_HAND and not app["only_self_id"]


def test_a_full_disk_leaves_no_half_copy(desk, monkeypatch):
    desk.filler()
    app = desk.ready()
    before = sorted(p.name for p in applications.folder(app["id"]).iterdir())

    def full(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(applications.os, "fsync", full)
    with pytest.raises(OSError):
        applications.save(app)
    assert sorted(p.name for p in applications.folder(app["id"]).iterdir()) == before


def test_a_switch_beside_a_record_that_cannot_be_read(desk):
    desk.filler()
    app = desk.ready()
    applications.approve(app, applications.digest(app))
    (applications.DIR / "greenhouse-11").mkdir()
    (applications.DIR / "greenhouse-11" / applications.RECORD).write_text("{")
    assert applications.stop() is False
    assert applications.stopped() and applications.load(app["id"])["state"] == READY


def test_a_reason_from_a_newer_form_filler_is_not_held_against_the_form(desk):
    desk.filler(read={"outcome": "not_sent", "why": "something_new"})
    with pytest.raises(Refused, match="Nothing was sent. Try again."):
        apply_form.read_form(desk.co, desk.row())


def test_what_an_ai_wrote_goes_unread_once_it_is_checked(real, monkeypatch):
    line, said = "Built nightly loads in Python and SQL for 40 reports", "I built nightly loads in Python for 40 reports at Initech."
    url = real.job(questions=[{"key": "first_name", "type": "text", "label": "First Name", "required": True},
                              {"key": "resume", "type": "file", "label": "Resume/CV", "required": True},
                              {"key": "question_2[]", "type": "list", "label": "Which tools have you used?", "many": True, "required": True,
                               "options": ["Python", "Go", "Rust"]},
                              {"key": "question_3", "type": "textarea", "label": "Why Globex?", "required": True}])
    own, profile = real.tmp / "own.pdf", real.tmp / "handoff" / "PROFILE.md"
    own.write_bytes(b"%PDF Pat's own")
    monkeypatch.setenv("RESUME_PATH", str(own))
    profile.parent.mkdir(exist_ok=True)
    profile.write_text(f"# Pat Doe\n### Data Engineer — Initech\n- {line}\n", encoding="utf-8")
    settings = applications.set_auto({"on": True, "ai_writing": True})
    row = real.row()
    job, text = apply_form.job_for_row(row), apply_kit._profile_text()
    folder = kit_files.kit_dir(real.co, job.url, job.role)
    folder.mkdir(parents=True, exist_ok=True)
    draft = {"after": "", "note": "", "hint": "", "required": True, "by": form_answers.DRAFT, "basis": line}
    (folder / kit_files.QUESTIONS_JSON).write_text(json.dumps({"role": job.role, "drafted": True, "profile": form_answers.profile_mark(text), "questions": [
        {**draft, "id": "a", "label": "Which tools have you used?", "kind": "choices", "options": ["Python", "Go", "Rust"], "answer": "Python"},
        {**draft, "id": "b", "label": "Why Globex?", "kind": "text", "options": [], "answer": said}]}), encoding="utf-8")
    ai_check.check(folder, form_answers.to_check(real.co, job), text, job, lambda system, user: json.dumps(
        {"checked": [{"id": r["id"], "ok": True} for r in json.loads(user.split("=== TO CHECK ===\n")[1])]}))
    app = apply_form.for_auto(real.co, row, apply_form.read_form(real.co, row), settings["since"], settings["ai_since"])
    app = apply_form.fill_in(real.co, app)
    assert app["state"] == READY and len(applications.unread(app)) == 2
    monkeypatch.setattr(auto_apply, "refuse", lambda *_, **__: None)
    app = apply_form.send(real.co, auto_apply.say_yes(real.co, app["id"])["id"])
    [sent] = real.practice.applications(url)
    assert app["state"] == APPLIED and sent["answers"]["question_3"] == said and len(applications.unread(app)) == 2
