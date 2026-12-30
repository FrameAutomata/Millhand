"""One application, from the board to the employer, as a person does it on a phone: the
real page in a real browser, the real server, the real form filler, and the made-up
employer of tests/practice_employer.py, who counts what arrives."""
from __future__ import annotations

import json
import os
import socket
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
import uvicorn  # noqa: E402

from pipeline import applications, form_runner, kit_files  # noqa: E402
from tests.test_apply_form import desk, real, runs  # noqa: E402, F401 - fixtures
from tests.test_form_runner import browser, practice  # noqa: E402, F401 - fixtures

PHONE = {"width": 390, "height": 844}


REPORT = """# Evaluation: Globex — Data Engineer

**URL:** {url}

## Machine Summary

```yaml
final_decision: Apply
top_strengths: ["Three years of Python services."]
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
    expect(phone.card).to_contain_text("Ready to send")
    _look(phone, "5-ready")
    assert phone.practice.applications(phone.url) == []
    [name] = applications.names()                # the link of a message, on a page nobody has open
    phone.page.goto(f"{phone.page.url.split('?')[0]}?application={applications.load(name)['ref']}")
    expect(phone.card).to_contain_text("Ready to send")
    phone.press("Approve and send")
    expect(phone.card).to_contain_text("Sent ✓")
    _look(phone, "6-sent")
    [sent] = phone.practice.applications(phone.url)
    assert sent["answers"]["question_3"].startswith("I have kept Python")
    assert phone.row()["status"] == "Applied" and phone.wrong == []
