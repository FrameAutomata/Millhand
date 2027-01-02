"""The form filler against a made-up employer (tests/practice_employer.py), in a
real browser, as the separate process it always is.

What matters most is counted by the employer's side: applications received, and
whether anything typed reached it before it should have."""
from __future__ import annotations

import base64
import io
import json
import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import yaml

from pipeline import form_runner
from tests import practice_employer

RESUME = b"%PDF-1.4 a made-up resume"
REQUIRE_BROWSER_ENV = "MILLHAND_REQUIRE_BROWSER"


def _why_no_browser() -> str:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "needs playwright (requirements-forms.txt)"
    try:
        with sync_playwright() as playwright:
            playwright.chromium.launch(**form_runner.launch_options(form_runner.GREENHOUSE)).close()
    except Exception as e:                        # noqa: BLE001 - whatever stops it, there is no browser
        return f"needs a Chromium that starts here ({type(e).__name__})"
    return ""


@pytest.fixture(scope="module")
def browser():
    """Skips where no browser starts, and fails there instead when the run says it
    must have one (CI does)."""
    if why := _why_no_browser():
        (pytest.fail if os.environ.get(REQUIRE_BROWSER_ENV) else pytest.skip)(why)


@pytest.fixture
def practice(browser):
    site = practice_employer.Practice()
    yield site
    site.close()


def _answers(**changes) -> dict:
    answers = {
        "first_name": {"text": "Ada"},
        "email": {"text": "ada@example.com"},
        "country": {"pick": ["Canada +1"]},
        "phone": {"text": "+1 214 555 0100"},
        "resume": {"file": {"name": "Ada - Resume.pdf", "type": "application/pdf",
                            "data": base64.b64encode(RESUME).decode()}},
        "candidate-location": {"find": "Springfield", "accept": ["Springfield, Illinois, United States"]},
        "question_1": {"pick": ["Yes"]},
        "question_2[]": {"pick": ["Go", "Python"]},
        "question_3": {"text": "Because it moves data.\nAnd I like data."},
        "keep": {"pick": ["Globex may keep it for a year."]},     # not to be had until the next is ticked
        "consent": {"pick": ["I agree to let Globex store my data."]},
    }
    answers.update({key.replace("__", "-"): value for key, value in changes.items()})
    return {key: value for key, value in answers.items() if value is not None}


_SEEN: dict[str, str] = {}


def _seen(practice, url) -> str:
    """The form's fingerprint, read once for each kind of posting: its address is no
    part of it."""
    posting = {k: v for k, v in practice.jobs[url.rsplit("/", 1)[1]].items() if k != "id"}
    kind = json.dumps(posting, sort_keys=True)
    if kind not in _SEEN:
        events, errors = practice_employer.run(practice, {"mode": "read", "url": url})
        assert "form" in events, (events, errors)
        _SEEN[kind] = events["form"]["seen"]
    return _SEEN[kind]


def _together(runs: dict) -> dict:
    """Several runs side by side, each a browser of its own. {name: result}."""
    with ThreadPoolExecutor(max_workers=4) as pool:
        going = {name: pool.submit(run) for name, run in runs.items()}
        return {name: run.result() for name, run in going.items()}


def _reason(done: dict) -> tuple:
    return done["outcome"], done.get("why")


def _send(practice, url, *, answers=None, seen=None, job=None, **how):
    """Fill in and send. Returns what `done` said."""
    events, _ = practice_employer.run(practice, {
        "mode": "send", "url": url, "answers": answers or _answers(), "blank": [],
        "seen": seen or _seen(practice, url), **(job or {})}, **how)
    return events["done"]


def _labels(done: dict) -> list[str]:
    return [q["label"] for q in done["detail"]]


# ── reading ──────────────────────────────────────────────────────────────────

def test_it_says_what_the_form_asks(practice):
    events, errors = practice_employer.run(practice, {"mode": "read", "url": practice.job(check="hidden")})
    form = events["form"]
    asked = {q["key"]: q for q in form["questions"]}
    assert events["done"] == {"outcome": "read"} and errors == ""
    assert (form["company"], form["title"], form["check"]) == ("Globex", "Data Engineer", "hidden")
    assert "website" not in asked                 # a box no person can see
    assert {k: (q["kind"], q["required"], q["many"]) for k, q in asked.items()} == {
        "first_name": ("text", True, False), "email": ("text", True, False),
        "country": ("list", True, False), "phone": ("text", False, False),
        "resume": ("file", True, False), "candidate-location": ("list", True, False),
        "question_1": ("list", True, False), "question_2[]": ("list", False, True),
        "question_3": ("text", False, False), "keep": ("choice", False, True), "consent": ("choice", True, True)}
    assert asked["question_1"]["label"] == "Are you authorized to work here?"
    assert asked["question_1"]["options"] == ["Yes", "No"]
    assert (asked["question_1"]["hint"], asked["question_3"]["hint"]) == ("Without sponsorship", "Up to 200 words")
    assert asked["consent"]["options"] == ["I agree to let Globex store my data."]
    assert any("Globex moves data." in words for words in form["words"])


def test_the_same_form_reads_the_same_and_a_changed_one_does_not(practice):
    agreed = [*practice_employer.QUESTIONS[:-1], {**practice_employer.QUESTIONS[-1], "options": ["I agree to anything."]}]
    postings = {"first": {}, "again": {}, "posting": {"posting": "Globex moves data, and now furniture."},
                "small print": {"small_print": "We record calls."}, "title": {"title": "Data Engineer II"},
                "consent": {"questions": agreed}}
    urls = {name: practice.job(**how) for name, how in postings.items()}
    seen = _together({name: lambda url=url: practice_employer.run(practice, {"mode": "read", "url": url})[0]["form"]["seen"]
                      for name, url in urls.items()})
    assert seen["first"] == seen["again"]
    assert len(set(seen.values())) == len(postings) - 1


# ── preparing ────────────────────────────────────────────────────────────────

# Everything a page might do with what is typed, each time a question is answered.
LEAKS = """
  const typed = JSON.stringify(state);
  new Image().src = `/image?${encodeURIComponent(typed)}`;
  new Image().src = `${on("my")}/image`;
  navigator.sendBeacon(send, typed);
  navigator.sendBeacon(`${on("my")}/beacon`, typed);
  fetch(send, { method: "POST", body: typed, keepalive: true }).catch(() => 0);
  const js = `fetch("${send}", { method: "POST", mode: "no-cors", body: ${JSON.stringify(typed)} })`;
  const url = URL.createObjectURL(new Blob([js], { type: "text/javascript" }));
  new Worker(url);
  new SharedWorker(url);"""


def test_preparing_fills_it_in_and_the_employer_gets_nothing(practice):
    url = practice.job(goodbye=True, then=LEAKS)
    events, errors = practice_employer.run(practice, {
        "mode": "prepare", "url": url, "answers": _answers(), "blank": []})
    held = events["held"]
    assert events["done"] == {"outcome": "prepared"} and errors == ""
    assert (held["later"], held["added"]) == (["candidate-location", "resume"], [])
    assert held["held"]["country"] == ["Canada +1"]       # the page shows "+1"
    assert held["held"]["phone"] == ["(214) 555-0100"]
    assert sorted(held["held"]["question_2[]"]) == ["Go", "Python"]
    assert base64.b64decode(held["picture"]).startswith(b"\xff\xd8")
    # Only the page itself was ever asked for, and nothing was sent back.
    assert {(method, path) for method, path, _ in practice.requests} <= {
        ("GET", "/globex/jobs/1000"), ("GET", "/favicon.ico")}


def test_a_question_that_appears_as_another_is_answered(practice):
    """It is reported with its choices, and approved like the rest: another wording
    by the time of sending is another question."""
    def asking(label):
        return practice.job(more=[
            {"key": "question_8", "type": "list", "label": "Do you hold a permit?", "options": ["Yes", "No"],
             "adds": {"when": "Yes", "question": {"key": "question_9", "type": "list", "label": label, "options": ["Yes", "No"]}}}])
    url, reworded = asking("Is it still valid?"), asking("Has it expired?")
    answers = _answers(question_8={"pick": ["Yes"]})
    done = practice_employer.run(practice, {"mode": "prepare", "url": url, "answers": answers})[0]["done"]
    assert (*_reason(done), _labels(done)) == ("not_sent", "unanswered", ["Is it still valid?"])
    assert done["detail"][0]["options"] == ["Yes", "No"]

    answers["question_9"] = {"pick": ["Yes"]}
    events, _ = practice_employer.run(practice, {"mode": "prepare", "url": url, "answers": answers})
    added = events["held"]["added"]
    assert [q["label"] for q in added] == ["Is it still valid?"]
    seen = _seen(practice, url)                   # one form as far as the first look goes
    runs = _together({
        "approved": lambda: _send(practice, url, answers=answers, seen=seen, job={"added": added}),
        "never seen": lambda: _send(practice, url, answers=answers, seen=seen),
        "reworded": lambda: _send(practice, reworded, answers=answers, seen=seen, job={"added": added})})
    assert {name: _reason(done) for name, done in runs.items() if name != "approved"} == dict.fromkeys(
        ("never seen", "reworded"), ("not_sent", "changed"))
    assert _labels(runs["reworded"]) == ["Has it expired?"]
    assert runs["approved"]["outcome"] == "confirmed" and len(practice.sent) == 1


# ── sending ──────────────────────────────────────────────────────────────────

def test_it_sends_exactly_what_was_given_once(practice):
    url = practice.job()
    before_go = []
    events, errors = practice_employer.run(
        practice, {"mode": "send", "url": url, "answers": _answers(), "blank": [], "seen": _seen(practice, url)},
        say="go\ngo\ngo", ready=lambda: before_go.append(list(practice.requests)))
    assert events["done"]["outcome"] == "confirmed" and errors == ""
    assert "Thank you for applying" in events["done"]["page"]
    [application] = practice.applications(url)
    assert application["answers"] == {
        "first_name": "Ada", "email": "ada@example.com", "country": ["Canada +1"], "phone": "+1 214 555 0100",
        "resume": "Ada - Resume.pdf", "candidate-location": ["Springfield, Illinois, United States"], "question_1": ["Yes"],
        "question_2[]": ["Go", "Python"], "question_3": "Because it moves data.\nAnd I like data.",
        "keep": ["Globex may keep it for a year."], "consent": ["I agree to let Globex store my data."]}
    # Before the go: the résumé, and nothing else. After it: one application.
    assert [(path, body) for method, path, body in before_go[0] if method == "POST"] == [("/upload", RESUME)]
    assert [path for method, path, _ in practice.requests if method == "POST"] == [
        "/upload", f"/send/jobs/{url[-4:]}"]


def test_it_says_it_is_automated(practice):
    """No disguise: the page's own question about it is answered truthfully, and the
    browser is started with nothing that would change the answer."""
    url = practice.job()
    _send(practice, url)
    assert practice.applications(url)[0]["robot"] is True
    options = form_runner.launch_options(form_runner.GREENHOUSE)
    assert set(options) <= {"headless", "chromium_sandbox", "args", "executable_path", "channel"}
    assert options["chromium_sandbox"] is True
    [arg] = options["args"]
    assert arg.startswith("--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE *.greenhouse.io, ")
    source = (practice_employer.ROOT / "pipeline" / "form_runner.py").read_text(encoding="utf-8")
    assert not re.search(r"user_agent|ignore_default_args|AutomationControlled|add_init_script|proxy=", source)


def test_without_the_go_nothing_is_sent(practice):
    url = practice.job()
    _seen(practice, url)
    for done in _together({say: lambda say=say: _send(practice, url, say=say) for say in (None, "stop", "")}).values():
        assert done == {"outcome": "not_sent", "why": "no_go", "detail": []}
    assert practice.applications(url) == []


def test_a_page_that_sends_itself_is_stopped(practice):
    """Its own button as a question is answered, and every other way out, long before
    the go. Another host hears nothing at all."""
    pressed = practice.job(then='if (q.key === "question_2[]") press();', questions=[
        q for q in practice_employer.QUESTIONS if q["key"] not in ("consent", "keep")])
    leaks = practice.job(then=LEAKS)
    done = _together({"pressed": lambda: _send(practice, pressed, answers=_answers(consent=None, keep=None), say=None),
                      "leaks": lambda: _send(practice, leaks, say=None)})
    assert {d["outcome"] for d in done.values()} == {"not_sent"}
    assert practice.sent == []
    assert not [path for _, path, _ in practice.requests if path in ("/image", "/beacon")]


@pytest.mark.parametrize("how", ["kill", "terminate"])
def test_stopping_the_runner_does_not_let_the_application_go(practice, how):
    """Neither one the page keeps trying to send, nor what it would send as it closes."""
    url = practice.job(goodbye=True, then="""
        window.trying ||= setInterval(() => navigator.sendBeacon(send, JSON.stringify(state)), 5);""")
    _seen(practice, url)

    def one(mode, last):
        process = practice_employer.start(practice)
        process.stdin.write(json.dumps({"mode": mode, "url": url, "answers": _answers(), "seen": _seen(practice, url)}) + "\n")
        process.stdin.flush()
        for line in process.stdout:
            if json.loads(line)["event"] == last:
                break
        time.sleep(0.5)
        getattr(process, how)()
        return process.wait(timeout=20)
    ended = _together({mode: lambda mode=mode, last=last: one(mode, last)
                       for mode, last in (("send", "ready"), ("prepare", "held"))})
    if how == "terminate" and os.name == "posix":
        assert ended["send"] == 143               # it tidied up after itself
    time.sleep(1.5)
    assert practice.sent == []


# ── what stops it ────────────────────────────────────────────────────────────

def test_it_never_starts_on_a_page_like_this(practice):
    pages = {"check": {"check": "shown"}, "login": {"login": True}, "no_form": {"no_form": True},
             "closed": {"redirect": "/globex"}, "moved": {"redirect": f"http://my.localhost:{practice.port}/refused"}}
    urls = {why: practice.job(**how) for why, how in pages.items()}
    done = _together({why: lambda url=url: _send(practice, url, seen="x") for why, url in urls.items()})
    assert {why: _reason(d) for why, d in done.items()} == {why: ("not_sent", why) for why in pages}
    assert practice.sent == [] and "/refused" not in [path for _, path, _ in practice.requests]


def test_a_posting_that_is_gone(practice):
    url = practice.job().replace("1000", "1999")
    assert practice_employer.run(practice, {"mode": "read", "url": url})[0]["done"]["why"] == "closed"


def test_a_hidden_check_stops_it_unless_the_job_says_otherwise(practice):
    url = practice.job(check="hidden")
    seen = _seen(practice, url)
    assert _send(practice, url, seen=seen)["why"] == "hidden_check"
    assert practice.applications(url) == []
    assert _send(practice, url, seen=seen, job={"hidden_check": "send"})["outcome"] == "confirmed"


def test_what_happens_between_the_last_look_and_the_go(practice):
    """The page goes on living while it waits. Each of these comes a second after
    the last answer, and the go a second after that."""
    late = {
        "check": "challenge()",
        "hidden_check": """form.append(make('<div class="grecaptcha-badge"></div>'))""",
        "changed": "form.append(make('<p>By applying you agree to pay Globex.</p>'))",
        "not_held": """state["keep"] = []; at("keep_0").checked = false""",
    }
    urls = {why: practice.job(then=f'if (q.key === "question_3") setTimeout(() => {{ {js}; }}, 5000);')
            for why, js in late.items()}
    done = _together({why: lambda url=url: _send(practice, url, ready=lambda: time.sleep(6)) for why, url in urls.items()})
    assert {why: _reason(d) for why, d in done.items()} == {why: ("not_sent", why) for why in late}
    assert practice.sent == []


def test_a_check_that_appears_at_the_button_stops_it(practice):
    url = practice.job(check="pressed")
    assert _reason(_send(practice, url, job={"hidden_check": "send"})) == ("not_sent", "check")
    assert practice.sent == []


def test_a_form_that_has_changed_since_it_was_approved(practice):
    seen = _seen(practice, practice.job())
    urls = [practice.job(**change) for change in (
        {"more": [{"key": "question_7", "type": "text", "label": "Shoe size?"}]},
        {"small_print": "By applying you agree to arbitration."},
        {"posting": "Globex moves data. Unpaid."})]
    done = _together({url: lambda url=url: _send(practice, url, seen=seen) for url in urls})
    assert list(done.values()) == [{"outcome": "not_sent", "why": "changed", "detail": []}] * 3
    assert practice.sent == []


def test_an_answer_the_form_cannot_take(practice):
    allowed, place = "Are you authorized to work here?", "Location (City)"
    cases = {
        "none, optional": (_answers(question_3=None), "unanswered", "Why Globex?"),
        "none, required": (_answers(question_1=None), "unanswered", allowed),
        "text for a list": (_answers(question_1={"text": "Yes"}), "unanswered", allowed),
        "two where one goes": (_answers(question_1={"pick": ["Yes", "No"]}), "unanswered", allowed),
        "not a choice": (_answers(question_1={"pick": ["Maybe"]}), "no_option", allowed),
        "other wording": (_answers(consent={"pick": ["I agree to something else."]}), "no_option", ""),
        "no such place": (_answers(candidate__location={"find": "Springfield", "accept": ["Springfield, Oregon, United States"]}),
                          "no_option", place),
        "a place its list hides": (_answers(candidate__location={"find": "Springfield, MO", "accept": practice_employer.PLACES[1:]}),
                                   "no_option", place),
        "either of two places": (_answers(candidate__location={"find": "Springfield", "accept": practice_employer.PLACES}),
                                 "two_options", place),
        "too long": (_answers(first_name={"text": "A" * 256}), "too_long", "First Name"),
        "file type": (_answers(resume={"file": {"name": "a.exe", "type": "x/y", "data": "AAAA"}}), "file_type", "Resume/CV"),
        "no such question": (_answers(question_9={"text": "an answer with no question"}), "gone", "question_9"),
    }
    url = practice.job()
    _seen(practice, url)
    done = _together({name: lambda answers=answers: _send(practice, url, answers=answers)
                      for name, (answers, _, _) in cases.items()})
    assert {name: (*_reason(d), _labels(d)) for name, d in done.items()} == {
        name: ("not_sent", why, [about]) for name, (_, why, about) in cases.items()}
    assert practice.sent == []


def test_a_question_is_left_blank_only_when_it_may_be(practice):
    drawn = {"key": "share", "type": "drawn", "label": "Share my data"}
    ticked = {"key": "offers", "type": "tick", "label": "", "options": ["Send me offers"], "ticked": True}
    plain, odd, already = practice.job(), practice.job(more=[drawn]), practice.job(more=[ticked])
    done = _together({
        "the job says so": lambda: _send(practice, plain, answers=_answers(question_3=None), job={"blank": ["question_3"]}),
        "it is required": lambda: _send(practice, plain, answers=_answers(question_1=None), job={"blank": ["question_1"]}),
        "it cannot be read": lambda: _send(practice, odd, job={"blank": ["share"]}),
        "the page ticked it": lambda: _send(practice, already, job={"blank": ["offers"]})})
    assert done.pop("the job says so")["outcome"] == "confirmed"
    assert "question_3" not in practice.applications(plain)[0]["answers"] and len(practice.sent) == 1
    assert {name: (d["why"], d["detail"][0]["key"]) for name, d in done.items()} == {
        "it is required": ("unanswered", "question_1"), "it cannot be read": ("unanswered", "share"),
        "the page ticked it": ("not_held", "offers")}


def test_a_resume_reader_does_not_get_the_last_word(practice):
    """At once, and it is typed over; late, and the run stops."""
    url = practice.job(reader=1)
    assert _send(practice, url)["outcome"] == "confirmed"
    assert practice.applications(url)[0]["answers"]["first_name"] == "Ada"

    late = practice.job(reader=2500)
    done = _send(practice, late, ready=lambda: time.sleep(3))
    assert (done["why"], _labels(done)) == ("not_held", ["First Name"])
    assert practice.applications(late) == []


def test_a_button_that_is_not_there_to_press(practice):
    urls = {"pages": practice.job(button="Next"), "covered": practice.job(cover=True)}
    done = _together({why: lambda url=url: _send(practice, url) for why, url in urls.items()})
    assert {why: _reason(d) for why, d in done.items()} == {why: ("not_sent", why) for why in urls}
    assert practice.sent == []


# ── what the employer says back ──────────────────────────────────────────────

def test_only_the_confirmation_page_counts(practice):
    """And it is sent once, whatever comes back."""
    code = {"code": "captcha-failed", "security_code_recipient": "a***@example.com"}
    cases = {
        "a code by email": ({"says": (428, code)}, "not_sent", "code"),
        "failed the check": ({"says": (428, {"code": "captcha-failed"})}, "not_sent", "check"),
        "did not like it": ({"says": (422, {"code": "invalid-attributes"})}, "not_sent", "refused"),
        "went straight to the thanks": ({"says": (303, "/globex/jobs/{id}/confirmation")}, "confirmed", None),
        "went somewhere else": ({"says": (303, "/globex"), "confirms": "never"}, "unconfirmed", "no_answer"),
        "broke": ({"says": (500, {})}, "unconfirmed", "no_answer"),
        "broke, and says check": ({"says": (500, {"code": "captcha-failed"})}, "unconfirmed", "no_answer"),
        "has it already": ({"says": (409, {})}, "unconfirmed", "no_answer"),
        "the line went dead": ({"says": "nothing"}, "unconfirmed", "no_answer"),
        "confirmation broke": ({"confirms": 500}, "unconfirmed", "no_page"),
        "no confirmation": ({"confirms": "never"}, "unconfirmed", "no_page"),
    }
    seen = _seen(practice, practice.job())
    urls = {name: practice.job(**how) for name, (how, _, _) in cases.items()}
    done = _together({name: lambda url=url: _send(practice, url, seen=seen, answer_seconds=6) for name, url in urls.items()})
    assert {name: _reason(d) for name, d in done.items()} == {
        name: (outcome, why) for name, (_, outcome, why) in cases.items()}
    assert done["broke"]["status"] == 500 and done["broke"]["picture"]     # for the person to judge by
    assert {name: len(practice.applications(url)) for name, url in urls.items()} == dict.fromkeys(cases, 1)


# ── the code it emails ───────────────────────────────────────────────────────

CODE = "AB12cd34"


def _coded(practice, *codes, seen, code_seconds=60, **how):
    """Send to an employer that wants a code first. (how it ended, what each `code` said,
    what the applications said the code was, how many the employer took)."""
    url = practice.job(**{"code": CODE, **how})
    events, _ = practice_employer.run(practice, {"mode": "send", "url": url, "answers": _answers(), "blank": [], "seen": seen, "code": "ask"},
                                      codes=codes, answer_seconds=6, code_seconds=code_seconds)
    arrived = practice.applications(url)
    assert all(a["answers"] == arrived[0]["answers"] for a in arrived)
    return (_reason(events["done"]), events["codes"], [a.get("security_code") for a in arrived],
            practice.taken.count(url.rsplit("/", 1)[1]))


def test_the_persons_code_sends_the_same_application_once_more(practice):
    seen = _seen(practice, practice.job())
    wrong = "XX12cd34"
    done = _together({name: lambda codes=codes, how=how: _coded(practice, *codes, seen=seen, **how) for name, (codes, how) in {
        "right": ([CODE], {}), "right at last": ([wrong, CODE], {}), "never right": ([wrong] * 4, {}),
        "none": ([""], {}), "none in time": ([None], {"code_seconds": 2}), "too short": (["AB12"], {}),
        "too late": ([wrong], {"dead": "expired-security-code"}), "too often": ([wrong], {"dead": "security-code-error"}),
        "and then nothing": ([CODE], {"says": "nothing"})}.items()})
    first = {"to": "a***@example.com", "length": 8, "wrong": False}
    asked = {name: [{k: v for k, v in each.items() if k != "seconds"} for each in codes] for name, (_, codes, _, _) in done.items()}
    assert asked.pop("right at last") == [first, {**first, "wrong": True}]
    assert asked.pop("never right") == [first, {**first, "wrong": True}, {**first, "wrong": True}]
    assert all(each == [first] for each in asked.values())
    assert {name: (how, sent, taken) for name, (how, _, sent, taken) in done.items()} == {
        "right": (("confirmed", None), [None, CODE], 1), "right at last": (("confirmed", None), [None, wrong, CODE], 1),
        "never right": (("not_sent", "wrong_code"), [None] + [wrong] * 3, 0),
        "none": (("not_sent", "no_code"), [None], 0), "none in time": (("not_sent", "no_code"), [None], 0),
        "too short": (("not_sent", "wrong_code"), [None], 0), "too late": (("not_sent", "dead_code"), [None, wrong], 0),
        "too often": (("not_sent", "dead_code"), [None, wrong], 0),
        "and then nothing": (("unconfirmed", "no_answer"), [None, CODE], 0)}
    late = done["right at last"][1]
    assert late[1]["seconds"] <= late[0]["seconds"] <= 60       # one wait for all of them


def test_only_being_asked_for_a_code_is_another_go(practice):
    """The boxes of the first try are still on the page, whatever the next answer is about."""
    seen = _seen(practice, practice.job())
    done = _together({why: lambda says=says: _coded(practice, CODE, CODE, seen=seen, says=says)[::2] for why, says in {
        "check": (403, {"code": "captcha-failed"}), "refused": (422, {"message": "You have already applied."}),
        "closed": (410, {})}.items()})
    assert done == {"check": (("not_sent", "check"), [None, CODE]), "refused": (("not_sent", "refused"), [None, CODE]),
                    "closed": (("not_sent", "refused"), [None, CODE])}


def test_the_wait_for_the_code(monkeypatch):
    """No page here: only what may go, for how long, and what a picture shows."""
    now, told, taken = [1000.0], [], {}
    monkeypatch.setattr(form_runner.time, "monotonic", lambda: now[0])
    run = form_runner.Run({"mode": "send", "seen": "x", "url": "https://job-boards.greenhouse.io/globex/jobs/12"},
                          form_runner.SITES, lambda event, **what: told.append(what["seconds"]), None)
    submit = "https://boards.greenhouse.io/globex/jobs/12"

    def person(end):
        assert not run._allowed("POST", submit)
        now[0] += 100
        return CODE
    run.js, run._told = lambda call, *_: {"codeLength": 8, "enterCode": True}[call], person
    run.go = True
    assert run._allowed("POST", submit)
    run.give_time(60)
    for wrong in (False, True):
        run.refused = True
        run._enter_code(wrong=wrong)
        # A page that sends by itself as the last letter goes in is ahead of our checks.
        assert not run._allowed("POST", submit)
        run.go = True
        assert run._allowed("POST", submit) and not run._allowed("POST", submit)
    run.clock.cancel()
    assert told == [600, 500] and run.ends == 1060 + form_runner.CODE_SECONDS      # one wait for every try
    run.page = SimpleNamespace(locator=lambda at: at, screenshot=lambda **how: taken.update(how) or b"x")
    run.picture()
    assert taken["mask"] == [run.site.dom["code"]]                                 # the code is kept nowhere


def test_nothing_else_goes_while_it_waits_for_the_code(practice):
    """The page changes, or tries to send by itself, once the code was asked for."""
    seen = _seen(practice, practice.job())
    done = _together({name: lambda does=does: _coded(practice, CODE, seen=seen, asked=does)[::2] for name, does in {
        "posting changed": 'document.querySelector(".job__description").textContent += " Unpaid."',
        "form changed": 'form.prepend(field({key: "new", type: "text", label: "Shoe size?", required: true}, true))',
        "answer changed": 'state.first_name = at("first_name").value = "Eve"',
        "a check": 'challenge()',
        "went away": 'location.assign("/globex")',
        "sends by itself": 'fetch(send, {method: "POST", body: "{}"}).catch(() => null)'}.items()})
    assert done.pop("sends by itself") == (("confirmed", None), [None, CODE])
    assert {name: how[1] for name, (how, sent) in done.items() if sent == [None] and how[0] == "not_sent"} == {
        "posting changed": "changed", "form changed": "changed", "answer changed": "not_held", "a check": "check",
        "went away": done["went away"][0][1]}


# ── what it keeps to itself ──────────────────────────────────────────────────

def test_a_link_that_is_no_form_it_knows_is_refused():
    for url in ("https://www.linkedin.com/jobs/view/1", "https://www.indeed.com/viewjob?jk=1",
                "https://my.greenhouse.io/globex/jobs/1", "https://job-boards.greenhouse.io.example.com/globex/jobs/1",
                "http://job-boards.greenhouse.io/globex/jobs/1", "file:///etc/passwd", ""):
        with pytest.raises(form_runner.Stop, match="bad_job"):
            form_runner.Run({"mode": "read", "url": url}, form_runner.SITES, None, None)


def test_what_a_greenhouse_run_may_reach():
    run = form_runner.Run({"mode": "send", "seen": "x",
                           "url": "https://job-boards.greenhouse.io/globex/jobs/12?gh_src=x"}, form_runner.SITES, None, None)
    assert run.url == "https://job-boards.greenhouse.io/globex/jobs/12"
    submit = "https://boards.greenhouse.io/globex/jobs/12"
    allowed = run._allowed
    assert allowed("GET", run.url) and allowed("POST", "https://grnhse-x.s3.amazonaws.com/")
    assert allowed("POST", "https://www.recaptcha.net/recaptcha/enterprise/reload?k=1")
    for method, url in (("GET", "https://www.linkedin.com/x"), ("GET", "https://my.greenhouse.io/users/self"),
                        ("GET", "https://grnhse-x.amazonaws.com.example.com/"), ("GET", "http://192.168.1.1/"),
                        ("GET", "https://www.google.com/search"), ("GET", "file:///etc/passwd"),
                        ("POST", "https://c.spl.greenhouse.io/track"), ("POST", submit)):
        assert not allowed(method, url), url
    run.go = True
    assert not allowed("POST", "https://boards.greenhouse.io/globex/jobs/13")
    assert allowed("POST", submit) and not allowed("POST", submit)
    assert run.posts == 1
    run.refused, run.turns = True, 2             # until it was told the code
    assert allowed("POST", submit) and not allowed("POST", submit)
    assert run.posts == 2 and run.refused is False


@pytest.mark.parametrize("given, held, same", [
    ("+1 214 555 0100", "(214) 555-0100", True), ("214 555 0100", "2145550100", True),
    ("214 555 0100", "555 0100", False), ("+1 214 555 0100", "+1 214 555 0101", False),
    ("0012345678", "12345678", False), ("Two\r\nlines ", "Two\nlines", True), ("Two lines", "Two", False)])
def test_what_counts_as_the_same_text(given, held, same):
    assert form_runner._agrees({"text": given}, [held]) is same


def test_a_file_name_is_compared_as_the_page_writes_it():
    file = {"name": "Zoe\u0308 \u2013 Resume.pdf", "type": "application/pdf", "data": "AAAA"}
    assert form_runner._agrees({"file": file}, ["Zo\u00eb \u2013 Resume.pdf"])


def test_after_the_go_an_error_is_never_a_no(capsys):
    """And what an error says may hold an answer, so only its kind is printed."""
    class Sent:
        posts, refused, slow, left = 1, False, False, False
    for error in (ValueError("Ada Lovelace"), form_runner.Stop("check")):
        assert form_runner._finish(Sent, error) == {"outcome": "unconfirmed", "why": "no_answer"}
    assert capsys.readouterr().err == "[form] ValueError\n"


@pytest.mark.parametrize("job", [b'{"url": "Jos\xe9"}\n', b"[]\n", b""])
def test_what_is_no_job_ends_at_once_and_is_no_failed_service(job):
    ended = subprocess.run([sys.executable, "-m", "pipeline.form_runner"], input=job,
                           capture_output=True, cwd=practice_employer.ROOT, timeout=30)
    assert [json.loads(line) for line in ended.stdout.splitlines()] == [
        {"event": "hello", "protocol": form_runner.PROTOCOL},
        {"event": "done", "outcome": "not_sent", "why": "bad_job", "detail": []}]
    assert ended.stderr == b"" and ended.returncode == 0


def _alone(monkeypatch, capsys, stdin) -> list[dict]:
    """main() in this process, with nothing to browse."""
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.setattr(form_runner.tempfile, "tempdir", None)
    monkeypatch.setattr(form_runner, "_browse", lambda run: {"outcome": "read"})
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(stdin))
    was = signal.getsignal(signal.SIGTERM)
    try:
        assert form_runner.main() == 0
    finally:
        signal.signal(signal.SIGTERM, was)
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_it_does_not_wait_for_ever_to_be_told_what_to_do(monkeypatch, capsys):
    monkeypatch.setattr(form_runner, "JOB_SECONDS", 0.2)
    says, listens = os.pipe()
    try:
        assert _alone(monkeypatch, capsys, open(says, "rb"))[-1]["why"] == "bad_job"
    finally:
        os.close(listens)


def test_a_job_too_large_to_be_one_is_none(monkeypatch, capsys):
    job = b'{"mode": "read", "url": "https://job-boards.greenhouse.io/globex/jobs/1", "more": "%s"}\n'
    assert _alone(monkeypatch, capsys, io.BytesIO(job % (b"x" * 50 * 2**20)))[-1]["outcome"] == "read"
    monkeypatch.setattr(form_runner, "JOB_LIMIT", 500)
    assert _alone(monkeypatch, capsys, io.BytesIO(job % (b"x" * 100)))[-1]["outcome"] == "read"
    assert _alone(monkeypatch, capsys, io.BytesIO(job % (b"x" * 1000)))[-1]["why"] == "bad_job"


@pytest.mark.skipif(os.name != "posix", reason="a pipe that breaks")
def test_nobody_listening_is_no_failure_either():
    process = subprocess.Popen([sys.executable, "-m", "pipeline.form_runner"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, cwd=practice_employer.ROOT)
    assert b"hello" in process.stdout.readline()
    process.stdout.close()
    _, errors = process.communicate(b"[]\n", timeout=30)
    assert process.returncode == 0 and errors == b""


def test_why_the_browser_did_not_start_is_said(monkeypatch, capsys):
    """Its first line never is the reason. What follows names the whole command, so not all of it."""
    playwright = pytest.importorskip("playwright.sync_api")

    class None_:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        @property
        def chromium(self):
            raise RuntimeError("BrowserType.launch: closed\n<launching> /x --no-sandbox-and-such --user=/home/ada\n"
                               "[1] Chromium sandboxing failed!\nother")
    monkeypatch.setattr(playwright, "sync_playwright", None_)
    with pytest.raises(form_runner.Stop, match="browser"):
        form_runner._browse(type("Run", (), {"site": form_runner.SITES[0]}))
    assert capsys.readouterr().err == ("[form] browser: BrowserType.launch: closed\n"
                                       "[form] browser: [1] Chromium sandboxing failed!\n")


def test_the_browser_is_started_without_the_callers_keys(monkeypatch):
    given = {**os.environ, "GEMINI_API_KEY": "k", "HOME": "/home/ada"}
    found = []
    monkeypatch.setattr(os, "environ", given)
    monkeypatch.setattr(form_runner.tempfile, "tempdir", None)
    monkeypatch.setattr(form_runner, "_browse", lambda run: found.append(dict(os.environ)) or {"outcome": "read"})
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(
        b'{"mode": "read", "url": "https://job-boards.greenhouse.io/globex/jobs/1"}\n')))
    was = signal.getsignal(signal.SIGTERM)
    try:
        assert form_runner.main() == 0
    finally:
        signal.signal(signal.SIGTERM, was)
    assert "GEMINI_API_KEY" not in found[0] and found[0]["HOME"] != "/home/ada"


def test_ci_runs_these_with_a_browser_or_fails():
    """Renamed on one side only, the switch would leave every browser test skipped
    and the job green."""
    jobs = yaml.safe_load((practice_employer.ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8"))["jobs"]
    [step] = [step for step in jobs["forms"]["steps"] if "test_form_runner.py" in step.get("run", "")]
    assert step["env"][REQUIRE_BROWSER_ENV] and "test_apply_form.py" in step["run"] and "test_application_page.py" in step["run"]


def test_only_what_a_browser_needs_is_kept_of_the_environment():
    kept = form_runner.own_environment({"PATH": "/bin", "GEMINI_API_KEY": "k", "GH_TOKEN": "t", "HOME": "/home/ada",
                                        "HTTPS_PROXY": "p", "PLAYWRIGHT_BROWSERS_PATH": "/b"}, "/tmp/x")
    assert kept == {"PATH": "/bin", "PLAYWRIGHT_BROWSERS_PATH": "/b", "HOME": "/tmp/x",
                    "TMPDIR": "/tmp/x", "TEMP": "/tmp/x", "TMP": "/tmp/x"}


def test_every_reason_has_words_for_the_person():
    source = "".join((practice_employer.ROOT / "pipeline" / name).read_text(encoding="utf-8")
                     for name in ("form_runner.py", "form_fill.js"))
    used = set(re.findall(r'Stop\("(\w+)"', source)) | set(re.findall(r'"why": "(\w+)"', source))
    used |= set(re.findall(r'(?:return|: |\? |why = )"(\w+_\w+|upload|disabled)"', source.split("(site) =>")[1]))
    assert used - {"disabled"} <= set(form_runner.WHY)
