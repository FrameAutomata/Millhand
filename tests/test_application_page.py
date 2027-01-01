"""One application, from the board to the employer, as a person does it on a phone: the
real page in a real browser, the real server, the real form filler, and the made-up
employer of tests/practice_employer.py, who counts what arrives."""
from __future__ import annotations

import json
import os
import socket
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
import uvicorn  # noqa: E402

from pipeline import applications, apply_form, form_runner, kit_files, packets, usual_answers  # noqa: E402
from tests import practice_employer  # noqa: E402
from tests.test_apply_form import desk, real, runs  # noqa: E402, F401 - fixtures
from tests.test_form_runner import browser, practice  # noqa: E402, F401 - fixtures

PHONE = {"width": 390, "height": 844}


REPORT = """# Evaluation: Globex — Data Engineer

**URL:** {url}

## Machine Summary

```yaml
final_decision: Apply
top_strengths: ["Three years of Python services."]
hard_stops: []
soft_gaps: ["No Airflow on record."]
```
"""


@pytest.fixture
def phone(real, monkeypatch):  # noqa: F811
    """The board on a phone, served from this process: one role, whose form asks for
    something of each kind."""
    from playwright.sync_api import expect, sync_playwright

    from pipeline.app import server
    expect.set_options(timeout=60_000)
    monkeypatch.setattr(server.features, "application_gaps", lambda *a, **k: [])
    monkeypatch.setattr(server.features, "kit_gaps", lambda *a, **k: [])
    monkeypatch.setattr(server, "_AUTO_EVERY", 1)
    for name, fresh in (("_cards_opened", {}), ("_auto_look", {"at": "", "wrong": ""}), ("_auto_settled", False)):
        monkeypatch.setattr(server, name, fresh)
    url = real.job(small_print="By applying you agree to the Globex terms.",
                   more=[{"key": "gender", "type": "list", "label": "Gender", "options": ["Female", "Male", "Decline to say"]}])
    (real.co / "reports").mkdir()
    (real.co / "reports" / "001-globex.md").write_text(REPORT.format(url=url), encoding="utf-8")
    real.tracker.write_text(real.tracker.read_text(encoding="utf-8").replace("| - |", "| [001](reports/001-globex.md) |"),
                            encoding="utf-8")
    kit = kit_files.kit_dir(real.co, url, "Data Engineer")
    kit.mkdir(parents=True)
    (kit / kit_files.QUESTIONS_JSON).write_text(json.dumps({"role": "Data Engineer", "questions": [
        {"id": "x", "label": "Why Globex?", "hint": "", "kind": "text", "options": [], "required": False, "by": "draft",
         "answer": "I have kept Python services healthy for three years.", "basis": "Python for three years"}]}),
        encoding="utf-8")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    app = uvicorn.Server(uvicorn.Config(server.app, log_level="warning"))
    thread = threading.Thread(target=app.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    with sync_playwright() as p:
        chrome = p.chromium.launch(**{**form_runner.launch_options(form_runner.GREENHOUSE), "args": []})
        page = chrome.new_page(viewport=PHONE, has_touch=True, is_mobile=True)
        page.set_default_timeout(60_000)
        wrong = []
        page.on("pageerror", lambda e: wrong.append(str(e)))
        page.on("console", lambda m: wrong.append(m.text) if m.type == "error" and "favicon" not in m.location["url"] else None)
        page.goto(f"http://127.0.0.1:{sock.getsockname()[1]}/")
        card = page.locator("#application-panel")

        def open_role():
            page.reload()
            page.click("#jobs tbody tr")
            page.click("#application-btn")

        def press(name, **how):
            card.get_by_role("button", name=name, **how).first.click()
        yield SimpleNamespace(**vars(real), url=url, page=page, open_role=open_role, press=press, wrong=wrong, card=card)
        chrome.close()
    app.should_exit = True
    thread.join(10)


def _look(phone, name):
    if at := os.environ.get("MILLHAND_LOOK"):
        phone.page.locator("#report-pane").evaluate("e => { e.style.position = 'static' }")
        phone.page.screenshot(path=f"{at}/{name}.jpg", full_page=True, type="jpeg", quality=70)
        phone.page.locator("#report-pane").evaluate("e => { e.style.position = '' }")


def test_try_again_when_the_code_was_not_entered(phone):
    """From the card that says it is theirs by hand, to sent."""
    from playwright.sync_api import expect
    phone.practice.jobs["1000"]["code"] = "AB12cd34"
    phone.open_role()
    phone.press("Fill in the form")
    phone.press("Yes, I agree")
    phone.press("✓ Approve")
    phone.press("Yes", exact=True)
    phone.press("☑ Tick this")
    phone.press("Fill in the form")
    phone.press("Approve and send")
    phone.press("I'll finish it by hand")
    expect(phone.card).to_contain_text("The employer's site turned it away")
    expect(phone.card).not_to_contain_text("It isn't sent again")
    _look(phone, "10-try-again")
    phone.press("Try again")
    expect(phone.card).to_contain_text("Go on only if no confirmation has come from them")
    _look(phone, "11-asked-again")
    phone.press("Yes, go on")
    phone.press("Yes, I agree")
    phone.press("Fill in the form")
    phone.press("Approve and send")
    box = phone.card.get_by_label("The code from your email")
    box.fill("AB12cd34")
    box.press("Enter")
    expect(phone.card).to_contain_text("The employer's confirmation page came up.")
    assert [a.get("security_code") for a in phone.practice.applications(phone.url)] == [None, None, "AB12cd34"]
    assert phone.wrong == []


def test_the_code_from_their_email(phone):
    """Asked for on the open card, wrong once, and entered after coming back by the message's link."""
    from playwright.sync_api import expect
    phone.practice.jobs["1000"]["code"] = "AB12cd34"
    phone.open_role()
    phone.press("Fill in the form")
    phone.press("Yes, I agree")
    phone.press("✓ Approve")
    phone.press("Yes", exact=True)
    phone.press("☑ Tick this")
    phone.press("Fill in the form")
    phone.press("Approve and send")
    expect(phone.card).to_contain_text("Approved")
    phone.page.reload()                          # as a phone does when they come back from their email
    strip = phone.page.locator("#code-wanted")
    strip.click()
    box = phone.card.get_by_label("The code from your email")
    expect(phone.card).to_contain_text("has emailed a code to a***@example.com")
    expect(phone.card).to_contain_text("Nothing more is sent until you enter it.")
    expect(phone.card).not_to_contain_text("You can close this page")
    _look(phone, "7-code")
    phone.page.click("#application-btn")         # put away: the board says so over whatever is open
    expect(strip).to_be_visible()
    phone.page.screenshot(path=f"{at}/9-strip.jpg", type="jpeg") if (at := os.environ.get("MILLHAND_LOOK")) else None
    strip.click()                                # and not under it, or this can't be pressed
    expect(box).to_be_visible()
    phone.page.evaluate("openAnswers()")         # nor under My answers, which lies over the card as well
    phone.page.screenshot(path=f"{at}/9b-over-answers.jpg", type="jpeg") if at else None
    phone.page.locator("#answers-code").click()
    expect(phone.page.locator("#answers-modal")).to_be_hidden()
    expect(box).to_be_visible()
    expect(strip).to_be_hidden()
    phone.press("Send it with this code")
    expect(phone.card).to_contain_text("Enter the code first.")
    box.fill("XX12")
    phone.press("Send it with this code")
    expect(phone.card).to_contain_text("8 letters and digits. This has 4.")
    box.fill("XX12cd34")
    box.press("Enter")
    expect(phone.card).to_contain_text("didn't take that code")
    expect(phone.card).to_contain_text("After that it is yours to finish by hand.")
    _look(phone, "8-wrong-code")
    [name] = applications.names()
    phone.page.goto(f"{phone.page.url.split('?')[0]}?application={applications.load(name)['ref']}")
    box.press_sequentially("AB12 cd34", delay=30)
    phone.page.wait_for_timeout(3500)            # and what they are typing survives the page asking how it goes
    expect(box).to_have_value("AB12 cd34")
    phone.press("Send it with this code")
    expect(phone.card).to_contain_text("Sent ✓")
    expect(strip).to_be_hidden()
    assert [a.get("security_code") for a in phone.practice.applications(phone.url)] == [None, "XX12cd34", "AB12cd34"]
    assert phone.practice.taken == ["1000"] and phone.row()["status"] == "Applied"
    assert [w for w in phone.wrong if "409" not in w] == []


def test_from_the_board_to_the_employer(phone):
    from playwright.sync_api import expect
    phone.open_role()
    _look(phone, "1-nothing-yet")
    phone.press("Fill in the form")
    expect(phone.card).to_contain_text("Needs your answers")
    _look(phone, "2-open")
    phone.press("Yes, I agree")
    expect(phone.card).to_contain_text("You said yes to this")
    phone.press("✓ Approve")
    expect(phone.card.get_by_text("Not approved")).to_have_count(0)
    question = phone.card.locator(".kit-question", has_text="Why Globex?")
    question.get_by_role("button", name="✎ Edit").click()
    question.locator("textarea").fill("I have kept Python services healthy, and like data.")
    _look(phone, "3-editing")
    question.get_by_role("button", name="Save").click()
    phone.press("Yes", exact=True)
    phone.press("☑ Tick this")
    expect(phone.card).not_to_contain_text("needs you")
    _look(phone, "4-answered")
    phone.press("Fill in the form")
    expect(phone.card).to_contain_text("Waiting for your OK")
    _look(phone, "5-ready")
    assert phone.practice.applications(phone.url) == []
    [name] = applications.names()                # the link of a message, on a page nobody has open
    phone.page.goto(f"{phone.page.url.split('?')[0]}?application={applications.load(name)['ref']}")
    expect(phone.card).to_contain_text("Waiting for your OK")
    phone.press("Approve and send")
    expect(phone.card).to_contain_text("Sent ✓")
    _look(phone, "6-sent")
    [sent] = phone.practice.applications(phone.url)
    assert sent["answers"]["question_3"].startswith("I have kept Python")
    assert phone.row()["status"] == "Applied" and phone.wrong == []


def test_auto_sends_one_with_no_tap_and_keeps_another_back(phone, monkeypatch):
    """Switched on in the panel. One they keep back on its card, and one nobody touches."""
    from playwright.sync_api import expect
    page, panel = phone.page, phone.page.locator("#auto-modal")
    own = phone.tmp / "own.pdf"
    own.write_bytes(b"%PDF Pat's own")
    monkeypatch.setenv("RESUME_PATH", str(own))
    phone.settings.write_text("searches:\n  - {name: anywhere, location: United States}\n" + phone.settings.read_text(encoding="utf-8"), encoding="utf-8")
    asks = {"questions": practice_employer.QUESTIONS[:6], "place": "Springfield, IL"}
    phone.practice.jobs["1000"].update(asks, small_print="")
    other = phone.practice.job(check="hidden", title="Platform Engineer", **asks)
    phone.board(("Globex", "Data Engineer", phone.url, "Evaluated"), ("Globex", "Platform Engineer", other, "Evaluated"))
    for n, url in ((1, phone.url), (2, other)):
        (phone.co / "reports" / f"{n}-x.md").write_text(REPORT.format(url=url), encoding="utf-8")

    def filled_in(num):                          # as the daily run does
        row = phone.row(num)
        app = apply_form.read_form(phone.co, row)
        assert apply_form.needs_nobody(phone.co, row, app)
        return apply_form.fill_in(phone.co, apply_form.for_auto(phone.co, row, app, applications.auto()["since"]))

    def save():
        panel.get_by_role("button", name="Save").click()
        expect(panel).to_contain_text("✓ Saved")
        page.screenshot(path=f"{at}/{30 + len(applications.names())}-panel.jpg", type="jpeg") if at else None
        panel.get_by_role("button", name="✕").click()
    at = os.environ.get("MILLHAND_LOOK")
    page.reload()
    page.get_by_role("button", name="Auto: off").click()
    expect(panel).to_contain_text("Never sent to: Initech.")
    page.screenshot(path=f"{at}/29-panel-off.jpg", type="jpeg") if at else None
    panel.get_by_label("Send applications by itself").check()
    panel.get_by_label("Minutes to wait").fill("60")
    panel.get_by_label("Only roles scored").fill("4")
    panel.get_by_label("From this hour").fill("0")
    panel.get_by_label("Until this hour").fill("24")
    save()
    expect(page.get_by_role("button", name="Auto: on")).to_be_visible()
    kept = filled_in("1")["id"]
    phone.open_role()
    expect(phone.card).to_contain_text("It goes by itself")
    _look(phone, "33-goes")
    phone.press("Don't send this one")
    expect(phone.card).to_contain_text("It waits for your yes. You kept this one for yourself.")
    _look(phone, "34-kept")
    page.click("#report-close")
    page.click("#auto-btn")
    panel.get_by_label("Minutes to wait").fill("0")
    save()
    filled_in("2")
    deadline = time.monotonic() + 60
    while not phone.practice.taken and time.monotonic() < deadline:
        time.sleep(0.2)
    page.wait_for_timeout(3000)                  # a few more looks
    assert phone.practice.taken == ["1001"] and len(phone.practice.applications(other)) == 1
    assert phone.practice.applications(phone.url) == [] and applications.load(kept)["state"] == "ready"
    assert [phone.row(n)["status"] for n in ("1", "2")] == ["Evaluated", "Applied"]
    page.click("#auto-btn")
    expect(panel).to_contain_text("Today 1 of 3. Last 7 days 1 of 10.")
    panel.locator(".modal-box").evaluate("e => e.scrollTo(0, e.scrollHeight)") if at else None
    page.screenshot(path=f"{at}/35-sent-list.jpg", type="jpeg") if at else None
    panel.get_by_role("button", name="Globex · Platform Engineer").click()
    expect(phone.card).to_contain_text("Sent by itself on")
    _look(phone, "36-sent")
    assert phone.wrong == []


def test_how_many_are_kept_ready_is_set_above_the_list(phone, monkeypatch):
    from playwright.sync_api import expect
    page, bar, at = phone.page, phone.page.locator("#ready-bar"), os.environ.get("MILLHAND_LOOK")
    (phone.co / "output").mkdir(exist_ok=True)
    (phone.co / packets.PACKETS_JSON).write_text("{}", encoding="utf-8")
    page.reload()
    expect(bar).to_be_hidden()
    page.get_by_role("button", name="Ready (0)").click()
    expect(bar).to_contain_text("The daily run keeps up to 5 roles ready, scored 4.0 or more, at most 2 at one employer.")
    page.screenshot(path=f"{at}/50-ready-line.jpg", type="jpeg") if at else None
    bar.get_by_role("button", name="Change").click()
    page.screenshot(path=f"{at}/51-ready-form.jpg", type="jpeg") if at else None
    bar.get_by_label("Only roles scored").fill("3.5")
    bar.get_by_label("Most to keep ready").fill("")
    bar.get_by_role("button", name="Save").click()
    assert page.evaluate("document.activeElement.value") == "3.5" and packets.settings()["limit"] == 5         # the browser says why
    bar.get_by_label("Only roles scored").fill("4.2")
    bar.get_by_role("button", name="Save").click()
    expect(bar).to_contain_text("The daily run gets every role ready that scored 4.2 or more, at most 2 at one employer.")
    page.screenshot(path=f"{at}/52-ready-saved.jpg", type="jpeg") if at else None
    assert packets.settings() == {"limit": None, "min_score": 4.2, "per_employer": 2} and phone.wrong == []
    page.get_by_role("button", name="Table").click()
    expect(bar).to_be_hidden()


def test_my_answers_from_the_keyboard_and_over_a_slow_line(phone):
    """Where the focus is, what a save under way may lose, and what else on the page needs to know."""
    from playwright.sync_api import expect
    page, mine = phone.page, phone.page.locator("#answers-modal")
    focused = "() => document.activeElement.textContent"
    kit = kit_files.kit_dir(phone.co, phone.url, "Data Engineer") / kit_files.QUESTIONS_JSON
    asks = json.loads(kit.read_text(encoding="utf-8"))
    asks["questions"].append({**asks["questions"][0], "id": "y", "by": "", "answer": "", "basis": "", "label": "Are you at least 18 years old?",
                              "kind": "choice", "options": ["Yes", "No"]})
    kit.write_text(json.dumps(asks), encoding="utf-8")
    page.reload()
    page.click("#jobs tbody tr")
    page.click("#kit-btn")
    question = page.locator("#kit-panel .kit-question", has_text="at least 18")
    expect(question).to_contain_text("You can answer this once for every form, in My answers.")
    page.click("#application-btn")               # so the card is open too, for what is said there
    page.click("#kit-btn")
    page.evaluate("""() => { const at = window.fetch; window.slow = 0;
        window.fetch = async (url, how) => { const r = at(url, how); if (how && how.method === "POST") await new Promise((go) => setTimeout(go, slow)); return r; }; }""")

    page.evaluate("answersUi.btn.focus(); openAnswers()")
    assert page.evaluate(focused) == "My answers"
    adult = mine.locator(".answers-fact", has_text="Are you 18")
    adult.get_by_role("checkbox").check()
    page.evaluate("slow = 1500")
    adult.get_by_role("button", name="Save").press("Enter")
    expect(adult.get_by_role("checkbox")).to_be_disabled()        # what is typed now would not be kept
    expect(adult).to_contain_text("✓ Saved")
    assert page.evaluate(focused) == "Save"
    mine.get_by_role("button", name="✕").press("Enter")
    assert page.evaluate("() => document.activeElement.id") == "answers-btn"
    expect(question).to_contain_text("✓ From My answers")

    asked = []
    said = lambda d: (asked.append(d.message), d.accept())
    page.evaluate("openAnswers()")
    adult.get_by_role("button", name="Clear").click()
    page.once("dialog", said)
    mine.get_by_role("button", name="✕").click()                  # before it is known to be cleared
    assert asked == ["Close without saving what you changed?"]
    expect(question).to_contain_text("You can answer this once for every form, in My answers.")

    page.evaluate("openAnswers()")
    home = mine.locator(".answers-fact", has_text="Where do you live?")
    home.get_by_label("City").fill("Springfield")
    home.get_by_label("Country").fill("Freedonia")
    home.get_by_role("button", name="Save").click()
    page.once("dialog", said)
    mine.get_by_role("button", name="✕").click()                  # before it is known to be refused
    assert len(asked) == 2
    expect(page.locator("#action-msg")).to_contain_text("My answers: not saved.")

    page.evaluate("slow = 0; openAnswers()")
    home.get_by_label("State").fill("IL")
    home.get_by_role("button", name="Save").click()
    can = mine.locator(".answers-fact", has_text="Can you work in the United States?")
    can.get_by_role("combobox").select_option("any")
    usual_answers.save(phone.co, "home", {**usual_answers.read(phone.co).facts["home"], "city": "Toronto", "state": "Ontario", "country": "Canada"})
    can.get_by_role("button", name="Save").click()                # it was asked about the United States
    expect(can).to_contain_text("Where you live has changed since this was asked.")
    you = mine.locator(".answers-fact", has_text="About you")
    you.get_by_label("gender").select_option("man")
    apply_form.save_about_you({"veteran": "never"})               # from another window meanwhile
    you.get_by_role("button", name="Save").click()
    expect(you).to_contain_text("✓ Saved")
    assert [i["name"] for i in apply_form.about_you() if i["value"]] == ["gender", "veteran"]
    you.get_by_label("veteran", exact=False).or_(you.get_by_label("military")).first.select_option("decline")
    apply_form.save_about_you({"gender": ""})
    you.get_by_role("button", name="Save").click()
    expect(you).to_contain_text("✓ Saved")
    assert [i["name"] for i in apply_form.about_you() if i["value"]] == ["veteran"]
    assert [w for w in phone.wrong if "409" not in w] == []


def test_my_answers_fill_in_what_every_form_asks(phone):
    """Answered once, from the card of a form that asks: what they cover needs nothing more."""
    from playwright.sync_api import expect
    page, mine = phone.page, phone.page.locator("#answers-modal")
    phone.practice.jobs["1000"].update(place="Springfield, IL", small_print="By applying, you acknowledge that you have read our Privacy Policy.")
    phone.practice.jobs["1000"]["questions"][7].update(label="Are you legally authorized to work in the United States?", hint="")
    phone.open_role()
    phone.press("Fill in the form")
    expect(phone.card).to_contain_text("Needs your answers")
    work = phone.card.locator(".kit-question", has_text="authorized to work")
    expect(work).to_contain_text("You can answer this once for every form, in My answers.")
    _look(phone, "20-near")
    phone.press("🗂 Answer once, in My answers")

    def fact(title):
        return mine.locator(".answers-fact", has=page.get_by_role("heading", name=title))

    home = fact("Where do you live?")
    expect(home).to_contain_text("This is from your setup. Save it if it's right.")
    expect(fact("Can you work in")).to_contain_text("Save where you live first.")
    page.screenshot(path=f"{at}/21-answers.jpg", type="jpeg") if (at := os.environ.get("MILLHAND_LOOK")) else None
    adult = fact("Are you 18")
    adult.get_by_role("checkbox").check()        # and what is typed elsewhere survives a save here
    expect(adult).to_contain_text("Not saved yet")
    home.get_by_label("State").fill("Ilinois")
    home.get_by_role("button", name="Save").click()
    expect(home).to_contain_text("Not saved. We don't know that state.")
    home.get_by_label("State").fill("IL")
    home.get_by_role("button", name="Save").click()
    expect(home).to_contain_text("✓ Saved")
    expect(adult.get_by_role("checkbox")).to_be_checked()
    can = fact("Can you work in the United States?")
    can.get_by_role("combobox").select_option("any")
    can.get_by_role("button", name="Save").click()
    expect(can).to_contain_text("✓ Saved")
    notices = fact("privacy notice")
    notices.get_by_role("checkbox").check()
    notices.get_by_role("button", name="Save").click()
    expect(notices).to_contain_text("✓ Saved")
    you = fact("About you")
    you.get_by_label("gender").select_option("man")
    you.get_by_role("button", name="Save").click()
    expect(you).to_contain_text("✓ Saved")
    if at:
        page.screenshot(path=f"{at}/22-about-you.jpg", type="jpeg")
    asked = []
    page.once("dialog", lambda d: (asked.append(d.message), d.accept()))         # the box ticked and never saved
    mine.get_by_role("button", name="✕").click()
    expect(mine).to_be_hidden()
    assert asked == ["Close without saving what you changed?"]
    expect(work).to_contain_text("From My answers.")
    phone.press("☑ Tick this")
    phone.press("✓ Approve")
    _look(phone, "23-covered")
    phone.press("Fill in the form")
    expect(phone.card).to_contain_text("Waiting for your OK")
    expect(phone.card).to_contain_text("Accepted for you, as you chose in My answers")
    phone.press("Approve and send")
    expect(phone.card).to_contain_text("Sent ✓")
    [sent] = phone.practice.applications(phone.url)
    assert (sent["answers"]["question_1"], sent["answers"]["gender"]) == (["Yes"], ["Male"])
    assert [w for w in phone.wrong if "409" not in w] == []
