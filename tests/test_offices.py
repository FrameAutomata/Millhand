"""Whether they can come to an office (pipeline/offices.py). What is answered were sentences
of real forms, with other towns and employers in them; `ASKED` was written to break the
reader, and anything there that is answered is a false statement in somebody's name."""
from __future__ import annotations

import time

import pytest

from pipeline import form_answers, offices
from pipeline import wordings as w
from tests.test_wordings import YES_NO, lines, person


def at(label, options=YES_NO, *, home=("Dallas", "TX"), miles=30, days=5, place="Dallas, TX", hint="", company="Globex", **more):
    """What is answered to it, "" when the person is asked."""
    facts = person(*home, office={"miles": miles, "days": days}, **more)
    item = {"label": label, "hint": hint, "kind": "choice" if options else "text", "options": list(options), "required": True}
    got = w.match(item, facts, {"company": company, "place": place, "asks_about": set()})
    assert not (got and got.answer and options) or got.answer in options
    return got.answer if got else ""


# ── what it answers, from Dallas ─────────────────────────────────────────────

YES = lines("""
Are you able to work from our Dallas office 3 days a week?
Can you commute to our Plano, TX office four days per week?
Would you be comfortable with a hybrid schedule?
Will you be able to work on-site?
Are you willing to come into our Irving, Texas office Mon-Thu?
This role is on-site in Dallas. Is this acceptable to you?
This is a hybrid position (3 days in office). Does that work for you?
This position is onsite 5 days per week at our Dallas, TX headquarters. Are you able to meet this requirement?
Are you able to work in the office 2-3 days per week?
Are you comfortable commuting to the office?
Are you able to work on-site at 1234 Main Street, Suite 200, Dallas, TX 75201?
I confirm that I can work on-site 5 days a week in Dallas.
I am willing and able to work entirely on-site.
Are you within a reasonable commuting distance to Dallas, TX or willing to relocate at your own expense?
Do you live within 50 miles of Dallas?
Do you live within commuting distance of our Richardson, TX office?
Are you currently located in the Dallas-Fort Worth area?
Are you located in the DFW metroplex?
Are you local to Dallas, TX? Are you able to come into the office 3-5 days per week?
Are you currently located within 60 miles of a hub city (San Francisco, Denver, Dallas, or New York City)?
Do you acknowledge that this is a hybrid role based in Dallas and you will be required to come into the office four days a week?
If the job is posted in Dallas, are you willing to work from the Dallas headquarters office 2-3 times weekly?
We're Hybrid 2-3 days a week in the office; we want to confirm you live within 50 miles of our downtown office (Dallas) P.S. Remote Applicants will not be considered
This role requires 3 days in the Dallas office- please confirm that this hybrid model will be doable for you.
Are you open to working in-person in one of our offices 25% of the time?
We work on a hybrid schedule where we come into office 3x/week and work remotely the remaining 2 days. In office schedules are set by location and team. Please confirm you can work in person at the location(s) of the job listed above per this schedule.
The person in this role is required to live within 50 miles commuting distance of the office where the role is listed. Are you currently based within 50 miles of the job location, or able to relocate there before your start date?
Do you live in Texas?
Are you willing to work in our office without relocation assistance?
Are you able to support a hybrid schedule in office Tuesday-Thursday in our Dallas, TX location?
Are you able and willing to report to the office location listed in the job description, in a hybrid capacity?
Are you located in or near Dallas, TX and willing to work a hybrid schedule?
Are you willing and able to work in our Dallas office 3 days/week (Tues/Wed/Thurs)? Please note: we are not able to provide relocation assistance at this time.
This position is 100 % onsite in our office, Monday \u2013 Friday. Can you commit to working from the office each day?*
This position requires that you physically work at the office at least 4 days per week at our Dallas, TX location under Globex's current hybrid work policy. Are you able to meet this requirement?
Does a hybrid schedule in our Dallas office work for you?
""")


@pytest.mark.parametrize("label", YES)
def test_a_yes_to_an_office_near_them(label):
    assert at(label) == "Yes"


# ── what it must leave to the person ─────────────────────────────────────────

ASKED = lines("""
Are you able to travel to our Dallas office?
Are you able to work weekends in our Dallas office?
Are you able to work nights on-site?
Are you currently working in our Dallas office?
Do you currently work at our Dallas office?
Have you ever worked in our Dallas office?
Are you based in our Dallas office?
Are you able to work from our Houston office 3 days a week?
Are you able to work from our Dallas and Houston offices?
Are you able to work from both our Dallas and Austin offices 2 days a week?
Are you able to work from our London, Dallas and Tokyo offices as required?
Are you willing to work from our office in Dallas or Houston as required by the company?
Are you willing to work in any of our offices?
Are you willing to work from all our locations?
Are you able to work onsite 6 days a week?
Are you open to working remotely?
Are you able to work remotely from Dallas?
Are you not able to work in our office?
Are you unable to work on-site?
Do you need to work from home?
Do you require a hybrid schedule?
Do you require an office in Dallas?
Do you need accommodation to work on-site?
Are you able to work on-site at customer locations?
Are you able to work from a client site 5 days a week?
Are you able to report on-site within 30 minutes?
Are you available to come to our office on Monday for an interview?
Are you able to work from our Dallas office until we open our Austin office?
Are you willing to relocate to Houston?
Do you live in Dallas County?
Do you live within 5 miles of our Dallas office?
Are you located in Irving?
Are you able to work from our Paris office?
Are you able to work from our Arlington, VA office?
Are you able to work from our office in Dallas, GA?
Are you able to work in an office in Mexico City?
Would you prefer to work in the office or hybrid?
Would you rather work on-site?
How many days a week are you able to work in our Dallas office?
Which days are you able to come into our office?
Do you have a car to commute to our office?
Are you able to commute to our office by car?
Do you have reliable transportation to commute to the office?
Is this role based in Dallas?
Is our Dallas office close to you, and do you have a badge?
Are you able to work from our Dallas office for 12 months?
Are you able to work from our Dallas office starting Monday?
Are you able to come to the office for training in Austin?
Are you able to come to our Dallas office on Monday?
Are you able to get out of the office 3 days a week?
Are you able to commute from Dallas to Plano?
Are you able to work with a hybrid team?
Are you comfortable working in an open office environment with a team of 50?
Are you able to support our Dallas office?
Are you able to manage our Dallas office?
Are you able to work 5 days a week?
Are you comfortable with our company?
Can you work in the US?
Do you live with someone who works in our Dallas office?
Do you agree to work in our office until further notice?
Are you authorized to work in our Dallas office?
Do you understand that the location of this role may be in Houston?
Do you live in the Dallas or Austin area and will you be able to attend our Austin office?
This is a hybrid position where you will be required to work on-site in Dallas, TX (Houston office) two days each week. Please confirm you're aware of the hybrid work model.
""")


@pytest.mark.parametrize("label", ASKED)
def test_a_question_that_asks_something_else_or_more_is_theirs(label):
    assert at(label) == ""


def test_nothing_is_said_of_an_office_before_they_said_how_far():
    item = {"label": YES[0], "hint": "", "kind": "choice", "options": YES_NO, "required": True}
    assert not w.match(item, person(), {"company": "Globex", "place": "Dallas, TX", "asks_about": set()}).answer


# ── how far, and how many days ───────────────────────────────────────────────

@pytest.mark.parametrize("label, days, answer", [
    ("Are you able to work from our Dallas office 4 days a week?", 3, ""), ("Are you able to work from our Dallas office 3 days a week?", 3, "Yes"),
    ("Are you able to work in the office 2-3 days per week?", 2, ""), ("Are you able to work Monday to Friday in our Dallas office?", 4, ""),
    ("Are you able to work on-site?", 4, ""), ("Are you able to work on-site?", 5, "Yes"),                       # every day, unless it says
    ("Would you be comfortable with a hybrid schedule?", 2, ""), ("Would you be comfortable with a hybrid schedule?", 3, "Yes")])
def test_no_more_days_than_they_said(label, days, answer):
    assert at(label, days=days) == answer


HYBRID = "This is a hybrid role{}. Are you able to work in our Dallas office?"


@pytest.mark.parametrize("label, need", [
    ("This is a full-time onsite role based in Dallas. Are you able to meet this requirement?", 5), ("This role is based in Dallas. Are you able to come in every day?", 5),
    ("This hybrid role is based in our Dallas office. Are you able to commute to the office daily?", 5), ("Are you able to work full time in our Dallas office?", 5),
    ("Are you able to report to our Dallas office?", 5), ("Are you able to work onsite in our Dallas office once hired?", 5),
    ("Are you located in the Dallas area and able to come in?", 5), ("Are you able to work in our Dallas office, and work from home on Fridays?", 4),
    (HYBRID.format(" with the option to work from home on Fridays"), 4), (HYBRID.format(" (work from home one day a week)"), 4), (HYBRID.format(""), 3),
    ("Are you able to work in our Dallas office Monday-Wednesday and Friday?", 4), ("Are you able to work in our Dallas office M/W/F?", 3),
    ("Are you able to work in our Dallas office 50% of the time?", 3), ("Are you able to work in our Dallas office between Monday and Friday?", 5),
    ("We are a hybrid company. This role is onsite in our Dallas office. Are you able to meet this requirement?", 5), ("We offer a hybrid schedule. This role is based onsite in Dallas. Are you able to work onsite?", 5),
    ("Do you live within 50 miles of our office and are you able to work 5 days a week?", 5), ("Are you local and able to work Monday-Friday?", 5),
    ("Are you able to work in our Dallas office 4 days a week remote on Fridays?", 4), ("Are you able to work in our Dallas office 4 days a week, and remote on Fridays?", 4),
    (HYBRID.format(" with 1-3 days remote"), 4), ("This is an onsite role with the option to work from home twice a month. Are you able to work from our Dallas office?", 5),
    ("Are you open to a full-time onsite role?", 5), ("Are you open to hybrid?", 3), ("Are you able to come to our Dallas office once or twice a week?", 2),
    ("Are you able to come to our Dallas office twice a month?", 1), ("Are you able to come to our Dallas office every Monday?", 1),
    ("Are you comfortable with our hybrid work model of 3 days in office and 2 days remote?", 3), ("Are you able to work in our Dallas office Tuesday to Thursday (3 days a week)?", 3)])
def test_every_way_of_saying_how_often(label, need):
    assert at(label, days=need) == "Yes" and at(label, days=need - 1) == ""


@pytest.mark.parametrize("label", [
    "Are you able to work 2 days a week in our Dallas office and 2 days a week in our Irving office?", "Are you able to work in our Dallas office 3 days a week and Fridays?",
    "This is a hybrid role: work from home 1 day and 4 days in our Dallas office. Are you able to meet this requirement?",
    "We work in our Dallas office Monday through Thursday and Friday from home. Are you comfortable with this schedule?", "This is a hybrid role (in office Mon-Thu, Fri remote). Are you able to work from our Dallas office?",
    "You will work 2 days a week in our Dallas office. You will work 2 days a week in our Irving office. Are you able to meet this schedule?"])
def test_days_said_twice_are_theirs(label):
    assert at(label, days=3) == ""


@pytest.mark.parametrize("miles, answer", [(20, ""), (40, "Yes")])
def test_their_own_distance_counts_beside_the_forms(miles, answer):
    for office in ("our office", "our Dallas office"):
        assert at(f"Are you located within 60 miles of {office} and able to work onsite 3 days a week?", home=("Fort Worth", "TX"), miles=miles) == answer
    assert at("Do you live within 60 miles of our Dallas office?", home=("Fort Worth", "TX"), miles=miles) == "Yes"       # asks for nothing else


@pytest.mark.parametrize("miles, answer", [(20, ""), (40, "Yes")])
def test_no_farther_than_they_said(miles, answer):
    assert at("Are you able to work in our Fort Worth, TX office?", miles=miles) == answer


# ── which town it means ──────────────────────────────────────────────────────

@pytest.mark.parametrize("label, place, home, answer", [
    ("Are you able to work in the office?", "Remote - US", ("Dallas", "TX"), ""), ("Are you able to work in the office?", "United States", ("Dallas", "TX"), ""),
    ("Are you able to work in the office?", "Houston, TX", ("Dallas", "TX"), ""), ("Are you able to work in the office?", "Dallas, GA", ("Dallas", "TX"), ""),
    ("Are you able to work from our office?", "Dallas, TX; New York, NY", ("Dallas", "TX"), "Yes"), ("Are you able to work from HQ?", "Dallas, TX; New York, NY", ("Dallas", "TX"), ""), ("Are you able to come to our corporate office once a month?", "Dallas, TX", ("Dallas", "TX"), ""),
    ("Are you able to come to our corporate office 3 days a week?", "Dallas, TX", ("Dallas", "TX"), "Yes"), ("Do you live within 50 miles of our headquarters?", "Dallas, TX; New York, NY", ("Dallas", "TX"), ""),
    ("Are you able to work in our Arlington office?", "Arlington, TX", ("Dallas", "TX"), "Yes"), ("Are you able to work in our Arlington office?", "Arlington, VA", ("Dallas", "TX"), ""),
    ("Are you able to work in our Arlington office?", "Arlington", ("Dallas", "TX"), ""), ("Are you able to work in our Arlington office?", "Washington, DC", ("Dallas", "TX"), ""),
    ("Are you able to work in the office?", "Athens, Greece", ("Athens", "GA"), ""), ("Are you able to work in our Athens office?", "Remote", ("Athens", "GA"), ""),
    ("Are you able to work in our Dublin office?", "Dublin", ("Dublin", "CA"), ""), ("Are you based in Dublin?", "Dublin, Ireland", ("Dublin", "CA"), ""),
    ("Are you based in Vancouver, Canada?", "Vancouver, Canada", ("Vancouver", "WA"), ""), ("Are you able to work from our Birmingham, UK office?", "Remote", ("Birmingham", "AL"), ""),
    ("Are you able to work from our Kansas City, MO office?", "Remote", ("Kansas City", "KS"), "Yes"), ("Do you live in Kansas City, MO?", "Remote", ("Kansas City", "KS"), ""),
    ("Do you live in Portland?", "Portland", ("Portland", "ME"), ""), ("Do you live in Portland, ME?", "Remote", ("Portland", "OR"), "No"),
    ("Are you based in Cambridge?", "Cambridge, UK", ("Cambridge", "MA"), ""), ("Are you based in London?", "London, UK", ("London", "KY"), ""),
    ("Do you live in New York?", "New York, NY", ("Buffalo", "NY"), ""), ("Do you live in New York?", "New York, NY", ("New York", "NY"), "Yes"), ("Do you live in Indiana?", "Indianapolis, IN", ("Indianapolis", "IN"), "Yes"),
    ("Are you currently located in Arizona?", "Tempe, US", ("Tempe", "AZ"), "Yes"),
    ("Do you live in LA?", "New Orleans, LA", ("New Orleans", "LA"), ""), ("Do you live in Manhattan?", "Manhattan, KS", ("Manhattan", "KS"), ""), ("Do you live in the Bay Area?", "Tampa, FL", ("Tampa", "FL"), ""),
    ("Do you live in NYC?", "New York, NY", ("New York City", "NY"), "Yes"), ("Are you already based in New-York?", "New York, NY", ("New York", "NY"), "Yes"), ("Are you already based in New York?", "New York, NY", ("Albany", "NY"), ""), ("Do you live in New York City?", "New York, NY", ("Brooklyn", "NY"), "Yes"), ("Do you live in NYC?", "New York, NY", ("Jersey City", "NJ"), ""),
    ("Are you able to work from our Vancouver office?", "Vancouver, BC", ("Portland", "OR"), ""), ("Are you able to work from our Vancouver office?", "Remote", ("Portland", "OR"), ""),
    ("Are you able to work from our Paris office?", "Paris, France; Dallas, TX", ("Paris", "TX"), ""), ("Do you live within 50 miles of Windsor?", "Remote", ("Detroit", "MI"), ""),
    ("Are you able to work from our San Francisco HQ 5 days a week?", "San Francisco, CA", ("San Francisco", "CA"), "Yes"), ("Are you located in the greater Seattle area?", "Seattle, WA", ("Seattle", "WA"), "Yes")])
def test_a_town_is_the_one_it_says(label, place, home, answer):
    assert at(label, place=place, home=home) == answer


# ── where they live ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("label", [
    "Do you currently reside in the city of Dallas?", "Do you live in one of the following cities: Dallas, Austin, Houston?", "Do you live and work in Dallas?", "Do you live in the city where this job is located?",
    "This role requires you to live in Dallas. Are you able to meet this requirement?", "Candidates must live in Dallas, TX. Are you able to meet this requirement?", "Do you live in Dallas proper?",
    "I confirm that I live in Dallas.", "Please confirm you currently live in the city of Dallas.", "Please confirm you are located in Dallas.", "Can you confirm you are based in Dallas, TX?",
    "Please confirm you are located in Dallas, TX or willing to relocate.", "This role is hybrid. Please confirm you are based in Dallas.", "Please confirm you work at our Dallas office.",
    "Candidates are based in Dallas. Are you able to work onsite 3 days a week?", "Candidates must be local and you must live in Dallas. Are you able to work onsite 3 days a week?",
    "Are you currently located in the Dallas area in Houston?", "Candidates must live in Dallas. Do you require relocation?", "You must live within 10 miles of our Dallas office. Will you require relocation?"])
def test_an_office_they_can_reach_is_not_where_they_live(label):
    assert at(label, home=("Plano", "TX")) == ""


@pytest.mark.parametrize("label, home", [
    ("Do you live in the Triangle?", ("Raleigh", "NC")), ("Do you live in the South Bay?", ("San Jose", "CA")), ("Do you live in Westchester?", ("White Plains", "NY")), ("Do you live in Midtown?", ("New York", "NY")),
    ("Do you live in Manhattan?", ("Brooklyn", "NY")), ("Do you live in Manhattan?", ("New York", "NY"))])
def test_a_part_of_town_is_not_a_far_town_of_that_name(label, home):
    assert at(label, home=home, place=", ".join(home)) == ""


def test_there_means_the_town_the_question_names():
    there, far = "I already live there", {"place": "Plano, TX", "home": ("Plano", "TX"), "miles": 50}
    for town, answer in (("Fort Worth", ""), ("Dallas", ""), ("Plano", there)):
        assert at(f"Are you willing to relocate to {town}?", ["Yes", "No", there], **far) == answer
    assert at("This role is based in our Fort Worth office. Do you live within 20 miles of the office?", **far) == ""
    assert at("Do you live within 20 miles of the office?", hint="This role is based in our Fort Worth office.", **far) == ""
    assert at("Do you currently live in the job location?", place="New York, NY", home=("Jersey City", "NJ")) == ""


@pytest.mark.parametrize("label, answer", [
    ("Are you located in Houston or willing to be based in Houston?", ""), ("Are you currently living in, or willing to live in, the Houston area?", ""), ("Do you live or want to live in Houston?", ""),
    ("Are you based in Houston?", "No"), ("Do you live in Paris, Texas?", "No"), ("Do you live in Fort Worth?", ""), ("Are you currently based in San Francisco?", "No"), ("Are you located in the Bay Area?", "No"),
    ("Do you live in Dallas or Fort Worth?", "Yes"), ("Do you live in the San Francisco Bay Area or New York City?", "No"),
    ("Are you currently based in or willing to relocate to Houston?", ""), ("Are you based in Houston and able to work on-site?", "")])
def test_no_is_only_said_of_where_they_live(label, answer):
    assert at(label) == answer


def test_moving_is_not_needed_for_an_office_near_them():
    asked = "This is a hybrid role based out of our {} headquarters. Do you require relocation?"
    assert at(asked.format("Dallas")) == "No" and at(asked.format("Houston")) == at(asked.format("Houston"), place="Houston, TX") == ""
    assert at("Are you willing to relocate to Dallas?", ["Yes", "No", "I already live there"]) == "I already live there"
    assert at("Are you willing to relocate to Dallas?") == "" and at("Will you require a relocation to work at Globex?") == "No"
    assert at("Would you need relocation assistance?", place="Remote - US") == "No" and at("Would you need relocation assistance?", place="Remote - US", move="yes") == ""
    assert at("Are you willing to relocate for future opportunities?", ["Yes", "No", "N/A"]) == "" and at("Are you willing to relocate?", ["Yes", "No", "N/A"]) == "N/A"
    for beside, answer in (("", "No"), ("This role is hybrid. ", ""), ("You will come into our office twice a month. ", "")):
        assert at(beside + "Do you require relocation?", place="Remote - US") == answer


# ── the choices ──────────────────────────────────────────────────────────────

LABEL = "Are you able to work from our Dallas office 3 days a week?"


@pytest.mark.parametrize("options, answer", [
    (["Yes", "No", "Not sure"], "Yes"), (["Yes, I can", "No, I can't"], "Yes, I can"), (["Yes", "Yes, if remote", "No"], "Yes"),
    (["Yes, I live in Dallas", "Yes, I would relocate", "No"], "Yes, I live in Dallas"), (["I am local", "I would relocate", "I want remote"], "I am local"),
    (["Yes, Dallas", "Yes, Houston", "No"], "Yes, Dallas"),
    (["Yes", "Yes, with accommodation", "No"], ""), (["Yes, 3 days", "Yes, 5 days", "No"], ""), (["Yes, but only 2 days", "No"], ""),
    (["Yes, I currently work there", "No"], ""), (["Yes, and I can travel", "No"], ""), (["Agree", "Disagree"], ""),
    (["I have a car", "I do not"], ""), (["Yes - I live within 10 miles", "Yes - I live within 50 miles", "No"], ""), (["1 day", "2 days", "3 days"], "")])
def test_the_one_choice_that_says_it_or_none(options, answer):
    assert at(LABEL, options) == answer


def test_what_stands_above_the_choices_counts_too():
    both, no = "I understand and can meet this requirement", "I am not able to"
    for label, answer in (("This role is based in our Dallas office 3 days a week.", both), ("This role is based in our Austin office 3 days a week.", ""), ("This role is based in our Dallas office 5 days a week.", "")):
        assert at(label, [both, no], days=3) == answer
    where = ["Dallas, TX - Hybrid", "Austin, TX - Hybrid", "Other Location"]
    assert at("Do you reside in one of the following locations?", where) == where[0] and at("Do you reside in one of the following locations?", where, home=("Plano", "TX")) == ""
    assert at("Do you reside in one of the following locations?") == ""                 # and nothing says which


def test_a_choice_can_say_too_much_for_them():
    options = ["Yes, I live in Dallas", "Yes, I would relocate", "No"]
    assert at(LABEL, options, home=("Irving", "TX")) == ""
    assert at(LABEL, ["Yes, 5 days a week", "No"], days=3) == ""
    assert at(LABEL, ["Yes, I am comfortable with an onsite role", "No"], days=3) == ""


# ── beside the question ──────────────────────────────────────────────────────

@pytest.mark.parametrize("home, answer", [(("Dallas", "TX"), "Yes"), (("Plano", "TX"), "")])
def test_a_second_question_for_those_who_arent_there(home, answer):
    assert at("Are you able to work from our Dallas office 3 days a week? If you are not currently based in Dallas, are you willing to relocate?", home=home) == answer
    assert at("Are you able to work in our Dallas office? If you are not available on weekends to help relocate customers, please do not apply.", home=home) == ""


def test_the_help_text_counts_too():
    asked = "Are you willing and able to commit to the hybrid policy?"
    assert at(asked, hint="We work out of the Dallas office on Monday, Wednesday, and Friday.") == "Yes"
    for hint in ("We work out of the Palo Alto office on Monday, Wednesday, and Friday.", "You will also travel to client sites.",
                 "We work out of the Dallas office and expect weekend shifts."):
        assert at(asked, hint=hint) == ""


@pytest.mark.parametrize("label, same", [
    ("Are you able to work from our office 3 days a week?", None), ("Do you live within 50 miles of the office?", None), ("Do you live in the area where the job is located?", None),
    ("Do you live in the Dallas area?", ""), ("What city do you live in?", "")])
def test_an_answer_about_one_job_is_not_used_for_another(label, same):
    assert form_answers._where({"label": label}, "US") == same


def test_what_a_form_says_to_agree_to_is_not_agreed_to_as_a_whole():
    for asked in ("the requirements of this position", "the requirements listed in the job description", "our policies", "the schedule", "the terms of this onsite role"):
        assert at(f"Are you able to meet {asked} in our Dallas office?") == at(f"This is an onsite role in Dallas. Do you agree to {asked}?") == ""


@pytest.mark.parametrize("part", ["work ", "office work ", "hybrid office ", "currently ", "in office schedule ", "Dallas, ", "3 days a week ", "within 50 miles of ", "a a ", "or relocate ", "in the office ", "(", "yes, ", "if hired, ", "1-", "50% of the time "])
def test_a_long_question_is_read_at_once(part):
    for label in (part * (1000 // len(part)), "Are you able to work in our " + part * (900 // len(part)) + "office?", *(start + part * (250 // len(part)) + "x?" for start in ("does this ", "please confirm this role is "))):
        started = time.perf_counter()
        at(label)
        assert time.perf_counter() - started < 1


def test_a_sentence_nobody_would_write_is_not_tried():
    for text, tried in (("office " * 7, True), ("office " * 8, False), (" ".join(map(str, range(70))), True), (" ".join(map(str, range(71))), False)):
        assert bool(offices._known(offices._Read(text.strip()), [r".*"], True)) == tried


def test_the_card_says_what_the_office_question_lacked():
    item = {"label": "Are you located in Irving?", "hint": "", "kind": "choice", "options": list(YES_NO), "required": True}
    got = w.match(item, person("Dallas", "TX", office={"miles": 30, "days": 5}), {"company": "Globex", "place": "Irving, TX", "asks_about": set()})
    assert (got.answer, got.why) == ("", "where you live doesn't settle this one")


def test_a_town_we_dont_know_measures_nothing():
    known, unknown = (w.home_of({"city": city, "state": "TX", "country": "United States"}) for city in ("Dallas", "Xyzzyville"))
    assert offices.knows(known) and not offices.knows(unknown)
    assert at(YES[0], home=("Xyzzyville", "TX")) == ""
