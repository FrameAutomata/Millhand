"""The person's usual answers (pipeline/usual_answers.py): what is kept, and what a form,
a kit and the board make of it. Which wordings each answers is tests/test_wordings.py's."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from pipeline import applications, apply_form, form_answers, usual_answers
from pipeline.applications import OPEN, READY, Refused
from tests.test_apply_form import FORM, GENDER, NAME, desk, q  # noqa: F401 - a fixture

HOME = {"street": "12 Elm Street", "city": "Dallas", "state": "TX", "zip": "75201", "country": "United States", "zone": "Central"}
OTHER_FORM = "https://job-boards.greenhouse.io/globex/jobs/78"
YES_NO = {"kind": "choice", "options": ["Yes", "No"]}
MAY_WORK = q("may", "Are you legally authorized to work in the United States?", **YES_NO)
MAY_WORK_THERE = q("there", "Are you legally authorized to work in the country you are applying in?", **YES_NO)
SPONSOR = q("sponsor", "Will you now or in the future require sponsorship?", **YES_NO)
BEFORE = q("before", "Have you ever worked for Globex?", **YES_NO)
PRIVACY = "By applying, you acknowledge that you have read our Privacy Policy."
THERE = {"place": "Dallas, TX"}


@pytest.fixture
def sheet(desk):  # noqa: F811
    """That desk, with a résumé. `save` answers facts, `items` is the form's questions by key."""
    (desk.co / "cv.md").write_text("# Pat Doe\n\n## Experience\n\nSupport Engineer, Initech\n", encoding="utf-8")

    filler = desk.filler             # it puts the form it makes in its own place

    def save(**facts):
        for fact, value in facts.items():
            usual_answers.save(desk.co, fact, value)

    def items(*questions, row="1", **form):
        filler(NAME, *questions, **{**THERE, **form})
        app = apply_form.start(desk.co, desk.row(row))
        return app, {i["id"]: i for i in apply_form.sort_out(desk.co, apply_form.job_for_row(desk.row(row)), app)}
    desk.board(("Globex", "Data Engineer", FORM, "Evaluated"), ("Globex", "Support Engineer", OTHER_FORM, "Evaluated"))
    return SimpleNamespace(**vars(desk), desk=desk, save=save, items=items,
                           job=lambda: apply_form.job_for_row(desk.row()), file=applications.DIR / usual_answers.FILE)


def _what(items, *keys):
    return [(items[k]["state"], items[k]["answer"]) for k in keys]


def test_answered_once_is_answered_on_every_form(sheet):
    assert _what(sheet.items(MAY_WORK, SPONSOR)[1], "may", "sponsor") == [("needed", ""), ("needed", "")]
    sheet.save(home=HOME, work={"status": "any"})
    app, items = sheet.items(MAY_WORK, SPONSOR)
    assert _what(items, "may", "sponsor") == [("filled", "Yes"), ("filled", "No")]
    assert items["may"]["source"] == "work" and not apply_form.unanswered(app, list(items.values()))
    assert apply_form.fill_in(sheet.co, app)["answers"]["sponsor"] == {"pick": ["No"]}


def test_what_the_profile_says_is_offered_and_never_an_answer(sheet):
    (sheet.co / "config" / "profile.yml").write_text(
        "location: {city: Dallas, state: TX, country: United States, requires_sponsorship: false}\n"
        "compensation: {target_range: $90K-110K}\n", encoding="utf-8")
    page = {f["id"]: f for f in usual_answers.page(sheet.co)}
    assert page["home"]["suggested"]["city"] == "Dallas" and page["pay"]["suggested"] == {"text": "$90K-110K"}
    assert page["home"]["value"] is None and page["work"]["suggested"] is None and usual_answers.read(sheet.co).facts == {}


@pytest.mark.parametrize("fact,value,says", [
    ("home", {**HOME, "country": "Freedonia"}, "country"), ("home", {**HOME, "state": "Txeas"}, "know that state"),
    ("home", {**HOME, "state": ""}, "Fill in your state"),
    ("home", {**HOME, "city": " "}, "City"), ("work", {"status": "maybe"}, "Choose"), ("work", {"status": ""}, "Choose"),
    ("before", {"also": "Hooli"}, "Tick"), ("adult", {"yes": "yes"}, "Tick"), ("pay", {"text": "9" * 500}, "most"),
    ("pay", {"text": "$90,000", "year": "$45 an hour"}, "whole year"), ("pay", {"open": True}, "Fill in “Pay”"),
    ("shoe size", {"text": "9"}, "Reload")])
def test_what_is_not_an_answer_is_refused_and_not_kept(sheet, fact, value, says):
    sheet.save(home=HOME)
    was = sheet.file.read_text(encoding="utf-8")
    with pytest.raises(Refused, match=says):
        usual_answers.save(sheet.co, fact, value)
    assert sheet.file.read_text(encoding="utf-8") == was


def test_an_answer_with_nothing_in_it_is_refused_or_takes_back_the_one_there(sheet):
    with pytest.raises(Refused, match="Choose"):
        usual_answers.save(sheet.co, "start", {})
    sheet.save(privacy={"yes": True})
    sheet.save(privacy={"yes": False})           # unticked, then Save
    assert usual_answers.read(sheet.co).facts == {}


def test_what_they_typed_is_theirs_whatever_it_holds(sheet):
    sheet.save(home={**HOME, "street": "{} Elm"}, pay={"text": "$90,000 {OTE $110,000}"})
    sheet_now = usual_answers.read(sheet.co)
    assert sheet_now.words["pay"] == "$90,000 {OTE $110,000}" and "{} Elm" in sheet_now.words["home"]


def test_negotiable_or_a_number_by_what_the_form_takes(sheet):
    pay, only = q("pay", "What are your salary expectations?"), q("only", "What is your desired salary (numbers only)?")
    sheet.save(home=HOME)
    # As it was saved before there was more to say than the pay.
    kept = json.loads(sheet.file.read_text(encoding="utf-8"))
    kept["facts"]["pay"] = {"value": {"text": "$90,000 to $110,000", "in": "US"}, "on": "2026-12-30T10:00:00", "replaced": ""}
    sheet.file.write_text(json.dumps(kept), encoding="utf-8")
    assert _what(sheet.items(pay, only)[1], "pay", "only") == [("filled", "$90,000 to $110,000"), ("needed", "")]
    sheet.save(pay={"text": "$90,000 to $110,000", "open": True, "year": "$95K"})
    app, items = sheet.items(pay, only)
    assert _what(items, "pay", "only") == [("filled", "Negotiable"), ("filled", "95000")]
    assert usual_answers.read(sheet.co).words["pay"] == "Negotiable, or $90,000 to $110,000"
    sheet.save(pay={"text": "$90,000", "open": True, "year": ""})
    assert _what(sheet.items(pay, only)[1], "only") == [("filled", "90000")]       # the one amount it says
    sheet.save(home={**HOME, "city": "Warsaw", "state": "", "zip": "", "country": "Poland", "zone": ""}, pay={"text": "15000 PLN"})
    assert usual_answers.read(sheet.co).facts["pay"]["year"] == ""                 # a month's, there


def test_saying_negotiable_keeps_the_number_they_approved_before(sheet):
    only = q("only", "What is your desired salary (numbers only)?")
    sheet.save(home=HOME, pay={"text": "$90,000 to $110,000"})
    item = sheet.items(only)[1]["only"]
    assert item["state"] == "needed" and "in My answers" in item["near"]["text"]
    _say(sheet, "only", "99000", only)
    _older(form_answers._approved_path())
    there = lambda: _what(sheet.items(only, row="2", title="Support Engineer")[1], "only")
    assert there() == [("filled", "99000")]
    sheet.save(pay={"text": "$90,000 to $110,000", "open": True})
    assert there() == [("filled", "99000")]
    sheet.save(pay={"text": "$95,000 to $115,000", "open": True})
    assert there() == [("needed", "")]


def test_saving_again_what_was_saved_before_there_was_more_to_say_changes_nothing(sheet):
    sheet.save(home=HOME, pay={"text": "$90,000"})
    kept = json.loads(sheet.file.read_text(encoding="utf-8"))
    kept["facts"]["pay"] = {"value": {"text": "$90,000", "in": "US"}, "on": "2026-12-30T10:00:00", "replaced": ""}
    sheet.file.write_text(json.dumps(kept), encoding="utf-8")
    app, _ = sheet.items(q("pay", "What are your salary expectations?"))
    app.update(state=applications.APPROVED, approved=applications.digest(app))
    applications.save(app, applications.APPROVED)
    shown = next(f for f in usual_answers.page(sheet.co) if f["id"] == "pay")
    sheet.save(pay={**shown["value"], "in": shown["in"]})
    assert applications.load(app["id"])["state"] == applications.APPROVED
    assert json.loads(sheet.file.read_text(encoding="utf-8"))["facts"]["pay"]["replaced"] == ""
    del kept["facts"]["pay"]["value"]["text"]    # what has to be there still has to
    sheet.file.write_text(json.dumps(kept), encoding="utf-8")
    assert usual_answers.read(sheet.co).facts == {}


def test_an_answer_is_about_the_country_its_question_named(sheet):
    """Another tab, or the box above, said they had moved."""
    sheet.save(home=HOME)
    assert {f["id"]: f["in"] for f in usual_answers.page(sheet.co)}["work"] == "US"
    sheet.save(home={**HOME, "city": "Toronto", "state": "Ontario", "country": "Canada"})
    for fact, value in (("work", {"status": "any"}), ("move", {"status": "yes"}), ("pay", {"text": "$90,000"})):
        with pytest.raises(Refused, match="has changed since"):
            usual_answers.save(sheet.co, fact, {**value, "in": "US"})
    assert set(usual_answers.read(sheet.co).facts) == {"home"}
    sheet.save(work={"status": "any", "in": "CA"})
    assert usual_answers.read(sheet.co).facts["work"] == "any"


def test_where_they_live_comes_first(sheet):
    with pytest.raises(Refused, match="where you live"):
        usual_answers.save(sheet.co, "work", {"status": "any"})


def test_the_office_is_measured_from_where_they_live(sheet):
    def first():
        return next(f["first"] for f in usual_answers.page(sheet.co) if f["id"] == "office")
    office = {"miles": "30", "days": "3"}
    assert first() == "Save where you live first."
    with pytest.raises(Refused, match="where you live"):
        sheet.save(office=office)
    sheet.save(home={**HOME, "city": "Xyzzyville"})
    assert "Xyzzyville" in first()
    with pytest.raises(Refused, match="Xyzzyville"):
        sheet.save(office=office)
    sheet.save(home=HOME, office=office)
    there = q("there", "Are you able to work from our Plano, TX office 3 days a week?", **YES_NO)
    more = q("more", "Are you able to work from our Plano, TX office 4 days a week?", **YES_NO)
    _, items = sheet.items(there, more)
    assert not first() and _what(items, "there", "more") == [("filled", "Yes"), ("needed", "")] and items["there"]["source"] == "office"


def test_an_office_they_said_yes_to_on_one_form_is_that_jobs_alone(sheet):
    asked = q("there", "Are you able to work from our office 3 days a week?", **YES_NO)
    app, items = sheet.items(asked)
    apply_form.answer(sheet.co, sheet.job(), app, items["there"], "Yes")
    assert _what(sheet.items(asked)[1], "there") == [("filled", "Yes")]
    assert _what(sheet.items(asked, row="2", place="Houston, TX")[1], "there") == [("needed", "")]


def test_moving_to_another_country_unsays_what_was_about_the_first(sheet):
    sheet.save(home=HOME, work={"status": "any"}, pay={"text": "$90,000"}, start={"weeks": "2"})
    sheet.save(home={**HOME, "city": "Toronto", "state": "Ontario", "zip": "", "country": "Canada", "zone": "Eastern"})
    assert set(usual_answers.read(sheet.co).facts) == {"home", "start"}
    page = {f["id"]: f for f in usual_answers.page(sheet.co)}
    assert page["work"]["ask"] == "Can you work in Canada?" and page["work"]["value"] is None


def test_a_file_that_cant_be_read_answers_nothing_and_is_left_alone(sheet, capsys):
    sheet.save(home=HOME, work={"status": "any"})
    for damage in ("{", '{"facts": [1]}', '{"facts": {"home": {"value": {"city": 3}}}}', sheet.file.read_text(encoding="utf-8").replace("any", "perhaps")):
        sheet.file.write_text(damage, encoding="utf-8")
        assert usual_answers.read(sheet.co).facts == {} and "Dallas" not in capsys.readouterr().out
    sheet.file.write_text("{", encoding="utf-8")
    assert _what(sheet.items(MAY_WORK)[1], "may") == [("needed", "")]
    with pytest.raises(Refused, match="read"):
        usual_answers.save(sheet.co, "start", {"weeks": "2"})
    assert sheet.file.read_text(encoding="utf-8") == "{"


def test_an_employer_taken_off_the_resume_since_is_still_one(sheet):
    sheet.save(before={"also": "Hooli", "all": True})
    assert _what(sheet.items(BEFORE)[1], "before") == [("filled", "No")]
    sheet.save(before={"also": "Hooli, Globex", "all": True})
    assert _what(sheet.items(BEFORE)[1], "before") == [("needed", "")]
    (sheet.co / "cv.md").write_text("# Pat Doe\n\nSupport Engineer, Globex\n", encoding="utf-8")
    sheet.save(before={"also": "", "all": True})
    (sheet.co / "cv.md").write_text("# Pat Doe\n\nSupport Engineer, Initech\n", encoding="utf-8")
    assert _what(sheet.items(BEFORE)[1], "before") == [("needed", "")]


# ── which answer counts ──────────────────────────────────────────────────────

def _older(path):
    """As if what is in the file had been said long before."""
    path.write_text(re.sub(r'"on": "\d{4}-', '"on": "2020-', path.read_text(encoding="utf-8")), encoding="utf-8")


def _say(sheet, key, answer, *questions, **form):
    """Answer one question on the card."""
    app, items = sheet.items(*questions, **form)
    apply_form.answer(sheet.co, sheet.job(), app, items[key], answer)


def test_the_newer_of_their_two_answers_counts(sheet, monkeypatch):
    times = iter([f"2026-12-30T10:00:{n:02}" for n in range(60)])
    now = SimpleNamespace(now=lambda *_: SimpleNamespace(isoformat=lambda **_: next(times)))
    monkeypatch.setattr(usual_answers, "datetime", now)
    monkeypatch.setattr(form_answers, "datetime", now)
    _say(sheet, "sponsor", "Yes", SPONSOR)
    assert _what(sheet.items(SPONSOR)[1], "sponsor") == [("filled", "Yes")]
    sheet.save(home=HOME, work={"status": "any"})
    assert _what(sheet.items(SPONSOR)[1], "sponsor") == [("filled", "No")]
    kept = form_answers._approved_path()         # one given since, on some other form
    kept.write_text(kept.read_text(encoding="utf-8").replace("2026-12-30T10:00:00", "2026-12-30T10:00:20"), encoding="utf-8")
    assert _what(sheet.items(SPONSOR)[1], "sponsor") == [("filled", "Yes")]
    while next(times) < "2026-12-30T10:00:30":
        pass
    sheet.save(work={"status": "any"})           # pressing Save again insists on it
    assert _what(sheet.items(SPONSOR)[1], "sponsor") == [("filled", "No")]


@pytest.mark.parametrize("place,then", [("London, UK", ("GBP 60,000", "Yes")), ("Austin, TX", ("$90,000", "Yes"))])
def test_an_answer_for_one_job_is_not_the_answer_everywhere(sheet, place, then):
    """What a job abroad, or one in the next town, asks of them is about that job."""
    pay = q("pay", "What are your salary expectations?")
    move = q("move", "Are you willing to relocate?", **YES_NO)
    commute = q("near", "Are you located within commuting distance of the office?", **YES_NO)
    sheet.save(home=HOME, pay={"text": "$90,000"}, move={"status": "no"})
    app, items = sheet.items(pay, move, commute, place=place)
    for key, answer in (("pay", then[0]), ("move", then[1]), ("near", "Yes")):
        apply_form.answer(sheet.co, sheet.job(), app, items[key], answer)
    assert _what(sheet.items(pay, move, commute, place=place)[1], "pay", "move", "near") == [("filled", a) for a in (*then, "Yes")]
    there = sheet.items(pay, move, commute, row="2", title="Support Engineer", place="Denver, CO")[1]
    assert _what(there, "pay", "move", "near") == [("filled", "$90,000"), ("filled", "No"), ("needed", "")]


def test_a_yes_for_a_job_that_names_no_country_is_for_that_job(sheet):
    """And is found again when a question the form showed later names one."""
    _say(sheet, "there", "Yes", MAY_WORK_THERE, place="Remote")
    assert _what(sheet.items(MAY_WORK_THERE, MAY_WORK, place="Remote")[1], "there") == [("filled", "Yes")]
    assert _what(sheet.items(MAY_WORK_THERE, row="2", title="Support Engineer", place="Remote")[1], "there") == [("needed", "")]


def test_once_they_said_where_they_live_the_profile_no_longer_does(sheet):
    where, country = q("where", "Location"), q("country", "Country")
    (sheet.co / "config" / "profile.yml").write_text(
        "candidate: {full_name: Pat Doe, location: 'Dallas, TX'}\nlocation: {country: United States}\n", encoding="utf-8")
    assert _what(sheet.items(where, country)[1], "where", "country") == [("filled", "Dallas, TX"), ("filled", "United States")]
    sheet.save(home={**HOME, "city": "Toronto", "state": "Ontario", "country": "Canada"})
    assert _what(sheet.items(where, country)[1], "where", "country") == [("filled", "Toronto, Ontario"), ("filled", "Canada")]


def _approved(sheet, *questions, **form):
    app, _ = sheet.items(*questions, **form)
    app = apply_form.fill_in(sheet.co, app)
    return applications.approve(app, applications.digest(app))


@pytest.mark.parametrize("change", [lambda s: s.save(work={"status": "needs"}), lambda s: s.save(work=None),
                                    lambda s: apply_form.save_about_you({"gender": "woman"}), lambda s: apply_form.save_about_you({"gender": ""})])
def test_one_they_approved_waits_when_they_change_what_is_in_it(sheet, change):
    sheet.save(home=HOME, work={"status": "any"})
    apply_form.save_about_you({"gender": "man"})
    app = _approved(sheet, SPONSOR, GENDER)
    sheet.save(home=HOME, work={"status": "any"})
    apply_form.save_about_you({"gender": "man"})                  # nothing new
    assert applications.load(app["id"])["state"] == applications.APPROVED
    change(sheet)
    held = applications.load(app["id"])
    assert (held["state"], held["approved"]) == (READY, "") and "You changed My answers" in held["why"]
    with pytest.raises(Refused):
        apply_form.send(sheet.co, app["id"])


def test_a_question_nobody_could_word_is_not_said_to_be_answered_once_there(sheet):
    odd = q("odd", "Do you hold a work visa of any description?", **YES_NO)
    assert sheet.items(odd, SPONSOR)[1]["odd"]["near"] is None and sheet.items(odd, SPONSOR)[1]["sponsor"]["near"]


def test_one_they_gave_for_this_role_is_not_undone_by_a_usual_one(sheet):
    move = q("move", "Are you open to relocation for this role?", **YES_NO)
    _say(sheet, "move", "Yes", move, place="Denver, CO")
    _older(form_answers._approved_path())
    sheet.save(home=HOME, move={"status": "no"})
    assert _what(sheet.items(move, place="Denver, CO")[1], "move") == [("filled", "Yes")]


def test_one_the_usual_answers_cant_give_goes_on_counting_until_they_say_something_else(sheet):
    odd = q("odd", "Do you hold a work visa of any description?", **YES_NO)
    sheet.save(home=HOME, work={"status": "any"})
    _say(sheet, "odd", "No", odd)
    _older(form_answers._approved_path())
    sheet.save(home={**HOME, "zip": "75202"}, work={"status": "any"})
    assert _what(sheet.items(odd)[1], "odd") == [("filled", "No")]
    sheet.save(work={"status": "needs"})
    items = sheet.items(odd)[1]
    assert _what(items, "odd") == [("needed", "")] and "sponsor me" in items["odd"]["near"]["text"]


def test_changing_one_on_a_card_changes_that_application_alone(sheet):
    sheet.save(home=HOME, work={"status": "any"})
    _say(sheet, "sponsor", "Yes", SPONSOR)
    assert _what(sheet.items(SPONSOR)[1], "sponsor") == [("filled", "Yes")]
    assert _what(sheet.items(SPONSOR, row="2", title="Support Engineer")[1], "sponsor") == [("filled", "No")]
    assert not form_answers._approved_path().exists()


def test_a_yes_about_an_unnamed_country_is_for_that_country(sheet):
    _say(sheet, "there", "Yes", MAY_WORK_THERE)
    assert _what(sheet.items(MAY_WORK_THERE)[1], "there") == [("filled", "Yes")]
    for place, then in (("Austin, TX", ("filled", "Yes")), ("Toronto, Ontario, Canada", ("needed", "")), ("Remote", ("needed", ""))):
        assert _what(sheet.items(MAY_WORK_THERE, row="2", title="Support Engineer", place=place)[1], "there") == [then], place


def test_one_from_before_countries_were_kept_is_asked_again_where_the_country_is_known(sheet):
    form_answers._approved_path().parent.mkdir(parents=True, exist_ok=True)
    form_answers._approved_path().write_text(json.dumps({"answers": [
        {"question": MAY_WORK_THERE["label"], "after": "", "answer": "Yes", "only": "", "on": "2026-12-27"},
        {"question": MAY_WORK["label"], "after": "", "answer": "Yes", "only": "", "on": "2026-12-27"}]}), encoding="utf-8")
    assert _what(sheet.items(MAY_WORK_THERE, MAY_WORK)[1], "there", "may") == [("needed", ""), ("filled", "Yes")]


# ── what stays theirs, and out of a prompt ───────────────────────────────────

AGREED = [                       # the fact, what they said, a question, its answer on the form
    ("bound", {"status": "some"}, "Are you currently subject to a non-compete agreement?", "No"),
    ("bound", {"status": "none"}, "Are you currently bound by any agreements with a former employer that may restrict your ability to work for Globex?", "No"),
    ("family", {"also": "Vandelay Industries", "all": True}, "Do you have any relatives currently employed by Globex?", "No"),
    ("check", {"status": "check"}, "Are you willing to submit to a background check?", "Yes"),
    ("record", {"status": "no"}, "I consent to my interview being recorded.", "No"),
    ("office", {"miles": "30", "days": "5"}, "Do you acknowledge that this is a hybrid role based in Dallas and you will be required to come into the office four days a week?", "Yes"),
    ("texts", {"status": "yes"}, "By selecting YES, I consent to receive SMS messages from Globex at the phone number provided on my job application.", "Yes"),
]


@pytest.mark.parametrize("fact, said, label, answer", AGREED)
def test_what_is_theirs_alone_to_agree_to_is_answered_once_they_did(sheet, fact, said, label, answer):
    asked = q("asked", label, **YES_NO)
    app, items = sheet.items(asked)
    assert (items["asked"]["state"], items["asked"]["answer"]) == ("needed", "")
    sheet.save(home=HOME, **{fact: said})
    items = {i["id"]: i for i in apply_form.sort_out(sheet.co, sheet.job(), app)}
    assert (items["asked"]["state"], items["asked"]["answer"], items["asked"]["source"]) == ("filled", answer, fact)


def test_what_ties_them_or_a_relative_there_is_asked_each_time(sheet):
    sheet.save(bound={"status": "tied"}, family={"also": "Globex", "all": True})
    _, items = sheet.items(q("bound", AGREED[0][2], **YES_NO), q("family", AGREED[2][2], **YES_NO))
    assert _what(items, "bound", "family") == [("needed", "")] * 2


def test_a_list_of_relatives_counts_only_once_it_is_all_of_them(sheet):
    with pytest.raises(applications.Refused):
        sheet.save(family={"also": "Vandelay Industries"})


def test_nothing_the_sheet_is_about_is_drafted_or_shown_to_the_ai(sheet, monkeypatch):
    sheet.save(home=HOME, work={"status": "later"}, pay={"text": "$91,234"})
    _say(sheet, "sponsor", "Yes", SPONSOR)
    asked = [{"id": "a", "label": SPONSOR["label"], "hint": "", "kind": "choice", "options": ["Yes", "No"], "required": True},
             {"id": "b", "label": "What are your salary expectations?", "hint": "", "kind": "text", "options": [], "required": True},
             {"id": "d", "label": "If yes, please explain:", "hint": "", "kind": "text", "options": [], "required": False},
             {"id": "e", "label": "Current Company", "hint": "", "kind": "text", "options": [], "required": True},
             {"id": "c", "label": "Which editor do you use?", "hint": "", "kind": "text", "options": [], "required": True}]
    asked.insert(1, asked.pop(2))                # the follow-up comes straight after its question
    monkeypatch.setattr(form_answers, "published", lambda *a: (asked, FORM, "Dallas, TX"))
    sent = []

    def caller(system, user):
        sent.append(user)
        return '{"answers": [{"id": "a", "answer": "No", "basis": ["Pat Doe"]}]}'
    for label, answer in (("Current mailing address", "9 Oak Lane"), ("Which shell do you use?", "Bash")):
        form_answers.save(sheet.job(), {"id": "x", "label": label, "after": "", "hint": "", "kind": "text", "options": []}, answer)
    form_answers.save(sheet.job(), {"id": "x", "label": "If yes, please explain:", "after": SPONSOR["label"], "hint": "", "kind": "text",
                                    "options": []}, "Student visa")
    form_answers.make(sheet.co, sheet.job(), urls=[FORM], profile="Pat Doe", jd="", caller=caller)
    assert "editor" in sent[0] and "Bash" in sent[0]
    assert not any(w in sent[0] for w in ("sponsor", "salary", "91,234", "Elm Street", "Oak Lane", "Student visa", "explain", "Current Company"))
    items = {i["id"]: i for i in form_answers.view(sheet.co, sheet.job(), profile="Pat Doe")["items"]}
    assert (items["a"]["status"], items["a"]["answer"]) == ("usual", "Yes") and items["b"]["answer"] == "$91,234"


def test_a_draft_from_an_older_kit_on_one_of_them_is_no_draft(sheet):
    items = [{"id": "a", "label": SPONSOR["label"], "after": "", "hint": "", "kind": "choice", "options": ["Yes", "No"],
              "required": True, "by": "draft", "answer": "No", "basis": "Pat Doe", "note": ""}]
    [shown] = form_answers._shown(sheet.co, sheet.job(), items, THERE)
    assert (shown["status"], shown["answer"], shown["near"]) == ("blank", "", {"fact": "work", "text": ""})


@pytest.mark.parametrize("label,options", [
    ("Are you a person of color?", ["Yes", "No"]), ("I identify as a first-generation professional (please select one):", ["Yes", "No"]),
    ("Which of these describes you?", ["This", "That", "I don’t wish to answer"]), ("Are you neurodivergent?", ["Yes", "No"]),
    ("Are you a member of the 2SLGBTQIA+ community?", ["Yes", "No"]), ("Are you BIPOC?", ["Yes", "No"]),
    ("Have you ever served in the armed forces?", ["Yes", "No"])])
def test_who_they_are_is_never_kept_with_the_answers_an_ai_is_shown(sheet, label, options):
    assert form_answers.whose(label, "", options) == form_answers.SELF_ID
    with pytest.raises(form_answers.NotSaved):
        form_answers.save(sheet.job(), {"id": "a", "label": label, "after": "", "hint": "", "kind": "choice", "options": options}, options[0])


@pytest.mark.parametrize("question", ["Are you a person of color?", "VeteranStatus"])
def test_one_kept_before_that_was_known_leaves_the_file(sheet, question):
    form_answers._approved_path().parent.mkdir(parents=True, exist_ok=True)
    form_answers._approved_path().write_text(json.dumps({"answers": [
        {"question": question, "after": "", "answer": "Yes", "only": "", "on": "2026-12-27"}]}), encoding="utf-8")
    assert form_answers._read_approved() == []
    form_answers.save(sheet.job(), {"id": "a", "label": "Which editor?", "after": "", "hint": "", "kind": "text", "options": []}, "Vim")
    assert question not in form_answers._approved_path().read_text(encoding="utf-8")


def test_a_question_that_may_be_declined_can_still_be_about_a_visa():
    assert form_answers.whose(SPONSOR["label"], "", ["Yes", "No", "Prefer not to say"]) == ""


# ── about you ────────────────────────────────────────────────────────────────

def test_what_they_say_of_themselves_fills_in_every_form_and_is_kept_apart(sheet):
    assert _what(sheet.items(GENDER)[1], "gender") == [("blank", "")]
    apply_form.save_about_you({"gender": "man", "race": "decline"})
    assert _what(sheet.items(GENDER)[1], "gender") == [("filled", "Male")]
    assert not sheet.file.exists() and "man" in (applications.DIR / applications.SELF_ID).read_text(encoding="utf-8")
    with pytest.raises(Refused):
        apply_form.save_about_you({"gender": "Male"})
    apply_form.save_about_you({"gender": ""})
    assert _what(sheet.items(GENDER)[1], "gender") == [("blank", "")]


def test_an_answer_to_a_forms_own_question_goes_first_until_they_change_what_they_say(sheet):
    app, items = sheet.items(GENDER)
    apply_form.keep_self_id(app, list(items.values()), {"gender": "Decline to self-identify"})
    apply_form.save_about_you({"gender": "man"})
    assert _what(sheet.items(GENDER)[1], "gender") == [("filled", "Decline to self-identify")]
    apply_form.save_about_you({"gender": "woman"})
    assert _what(sheet.items(GENDER)[1], "gender") == [("filled", "Female")]


def test_ethnicity_may_have_been_either_of_two(sheet):
    ethnicity = q("eth", "Ethnicity", "choice", required=False, options=["Hispanic or Latino", "White", "Decline to self-identify"])
    apply_form.save_about_you({"hispanic": "yes"})
    app, items = sheet.items(ethnicity)
    apply_form.keep_self_id(app, list(items.values()), {"eth": "Hispanic or Latino"})
    apply_form.save_about_you({"hispanic": "no"})
    assert _what(sheet.items(ethnicity)[1], "eth") == [("blank", "")]


def test_one_left_empty_on_a_card_stays_blank_there(sheet):
    apply_form.save_about_you({"gender": "man"})
    app, items = sheet.items(GENDER)
    assert apply_form.keep_self_id(app, list(items.values()), {"gender": ""}) == 0
    assert _what(sheet.items(GENDER)[1], "gender") == [("blank", "")] and apply_form.about_you()[1]["value"] == "man"


# ── privacy notices ──────────────────────────────────────────────────────────

def test_a_privacy_notice_is_accepted_only_once_they_said_so(sheet):
    app, _ = sheet.items(words=["Apply", PRIVACY])
    assert [a["text"] for a in app["asks"]] == [PRIVACY] and app["agreed"] == []
    sheet.save(privacy={"yes": True})
    app, items = sheet.items(words=["Apply", PRIVACY])
    app = apply_form.fill_in(sheet.co, app)
    assert app["state"] == READY and app["agreed"] == [PRIVACY]
    usual_answers.save(sheet.co, "privacy", None)
    app = apply_form.fill_in(sheet.co, app)
    assert app["state"] == OPEN and app["agreed"] == []


def test_a_notice_they_no_longer_accept_is_asked_again_when_the_form_is_read_again(sheet):
    more = "By applying, you agree to our Privacy Policy and to resolve any dispute by arbitration."
    sheet.save(privacy={"yes": True})
    app, _ = sheet.items(words=["Apply", PRIVACY, more])
    apply_form.agree(app, more)
    usual_answers.save(sheet.co, "privacy", None)
    for _ in range(2):
        app, _ = sheet.items(words=["Apply", PRIVACY, more])
        assert app["agreed"] == [more]           # which they said yes to themselves


def test_anything_more_than_the_privacy_notice_is_still_shown(sheet):
    sheet.save(privacy={"yes": True})
    more = "By applying, you agree to our Privacy Policy and to resolve any dispute by arbitration."
    app, _ = sheet.items(words=["Apply", more])
    assert app["agreed"] == [] and apply_form.unanswered(app, []) == 1


# ── at the terminal ──────────────────────────────────────────────────────────

def test_the_terminal_keeps_what_is_there_on_enter(sheet, capsys):
    sheet.save(home=HOME, work={"status": "later"}, before={"also": "Hooli", "all": True}, adult={"yes": True})
    apply_form.save_about_you({"gender": "man"})
    was = usual_answers.read(sheet.co).facts, apply_form.about_you()
    assert apply_form.usual(sheet.co, lambda prompt: "") == 0
    assert (usual_answers.read(sheet.co).facts, apply_form.about_you()) == was and "Not saved" not in capsys.readouterr().out


def test_the_terminal_says_what_is_from_their_setup_and_what_was_not_saved(sheet, capsys):
    (sheet.co / "config" / "profile.yml").write_text("compensation: {target_range: $90K-110K}\n", encoding="utf-8")
    typed = {"City": "Dallas", "State": "Txeas", "Country": "United States"}
    apply_form.usual(sheet.co, lambda prompt: next((v for k, v in typed.items() if prompt.strip().startswith(k)), ""))
    said = capsys.readouterr().out
    assert "know that state" in said and "Saved, except: Where do you live?" in said and "Run this again" in said
    sheet.save(home=HOME)
    asked = []
    apply_form.usual(sheet.co, lambda prompt: asked.append(prompt) or "")
    said = capsys.readouterr().out
    assert said.count("from your setup") == 1 and said.rstrip().endswith("Saved.")


def test_enter_at_the_terminal_puts_nothing_back(sheet):
    """What was taken back in another window meanwhile stays taken back, and nothing is given a new date."""
    sheet.save(home=HOME, work={"status": "any"})
    apply_form.save_about_you({"gender": "man", "veteran": "never"})
    _older(sheet.file)
    was = sheet.file.read_text(encoding="utf-8")

    def enter(prompt):
        if "[Man]" in prompt:
            apply_form.save_about_you({"gender": ""})
        return ""
    apply_form.usual(sheet.co, enter)
    assert sheet.file.read_text(encoding="utf-8") == was
    assert [item["name"] for item in apply_form.about_you() if item["value"]] == ["veteran"]


def test_the_terminal_saves_and_empties(sheet):
    sheet.save(home=HOME, work={"status": "later"}, adult={"yes": True})
    said = {"City": "Austin", "Pay": "$95,000", "a number [Yes for now": "1", "Yes, I am": "no", "Street": "-"}
    apply_form.usual(sheet.co, lambda prompt: next((v for k, v in said.items() if prompt.strip().startswith(k)), ""))
    facts = usual_answers.read(sheet.co).facts
    assert (facts["home"]["city"], facts["home"]["street"], facts["work"], facts["pay"]["text"]) == ("Austin", "", "any", "$95,000")
    assert "adult" not in facts
