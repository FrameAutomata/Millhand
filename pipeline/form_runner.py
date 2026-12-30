"""Fill in one employer's application form in a browser of its own, and send it
only when told to.

    python -m pipeline.form_runner        (one job on stdin, as a line of JSON)

pipeline/apply_form.py calls this, as a process of its own or, where FORM_RUNNER_SOCKET
names one, as a service on a unix socket that systemd starts it on. It decides nothing:
which roles, whose answers and whether to send are the caller's, and there is no AI in
it. A job is

    {"mode": "read" | "prepare" | "send", "url": the form's address,
     "answers": {question key: {"text": ...} | {"pick": [choices]} |
                 {"find": what to type, "accept": [choices that will do]} |
                 {"file": {"name", "type", "data" (base64)}}},
     "blank": [keys of optional questions to leave alone],
     "seen": the form's fingerprint when the person approved it (send),
     "added": the questions `held` said appeared as others were answered (send),
     "hidden_check": "send" to send although the page checks for bots,
     "code": "ask" to wait for the code the employer's site may email the person (send)}

and what happens comes back on stdout, a line of JSON each: `hello` (which PROTOCOL
this is, said before anything is read, since a service and a board are updated apart),
`form` (what it asks), `held` (what it holds once filled, with a picture), `ready` (send
only: it then waits for the line "go"), `code` (it waits for a line with the code) and
`done`, always last. It exits 0 once it has said how it ended, whatever that was: a form
left to the person is no failed service.

- **read** opens the form and says what it asks. **prepare** fills it in with the
  network cut off before the first letter is typed, then kills the browser, so the
  employer gets nothing. Files and look-ups need the network and wait for send.
- **send** fills it in, waits for "go", checks everything again and presses Submit
  once. It attaches the files and types the look-ups before "go", so start one only
  after the person has approved.
- The request that sends an application is refused before "go" and let through once
  after it, so with no "go" it is certain that none was sent. `confirmed` needs the
  employer's own confirmation page, `not_sent` after "go" the employer's own no, and
  everything between is `unconfirmed`. A run that ends without `done` was killed:
  unconfirmed if it had been told to go. **Never send again after a "go"** whatever
  came back: Chrome itself repeats a request whose connection dropped, as it does for
  a person, so even a no can be the answer to the second of two.
- **The one exception is the employer's site asking for it**: it refused the application
  until it is told a code it has just emailed the person, "to confirm you're a human".
  The page stays open for `CODE_SECONDS`, nothing may be sent meanwhile, and the same
  application goes once more with each code the person gives, `CODE_TRIES` at most. The
  code is theirs to read and to give: nothing here or in the caller may read their email.
  When they gave none, the caller may start over if they ask it to (`applications.let_go`).

It stops at any question the job does not cover, any change since `seen`, a form
that ends up holding something else, a login, and any bot check it can see. It has
no way past a check and hides nothing about itself: the browser says it is
automated, and stays that way.

What is printed is private (the answers, the picture). stderr names only the kind
of error. The caller's environment, keys included, is dropped before the browser
starts. The page is taken to be the hiring system's own: one written to leak what is
typed into it still could, by WebRTC or a speculative prefetch, though it could not
send the application."""
from __future__ import annotations

import base64
import contextlib
import fnmatch
import hashlib
import json
import os
import queue
import re
import signal
import sys
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from pipeline.agent_cli import resolve_chromium
from pipeline.stdio import line_buffer_stdout

ENGINE = Path(__file__).with_name("form_fill.js")

# Where a caller finds this as a service. On a hosted board only the environment of
# whoever runs it can say so, never the person's .env (hosted.board_dotenv).
SOCKET_ENV = "FORM_RUNNER_SOCKET"
PROTOCOL = 1                 # raise it with any change that a caller from before can't live with
JOB_SECONDS = 30             # connected, and waiting to be told what to do
JOB_LIMIT = 72 * 2**20       # characters: room for the largest file Playwright takes, 50 MB, which is 70 million
HOLD_SECONDS = 120           # filled in and waiting for "go"
ANSWER_SECONDS = 60          # pressed, and waiting to hear
CODE_SECONDS = 600           # waiting for the person's code, wrong ones included
CODE_TRIES = 3
MAX_SECONDS = 420            # the whole run, and CODE_SECONDS more once a code is asked for; the browser is killed then

READ, PREPARED, CONFIRMED, NOT_SENT, UNCONFIRMED = (
    "read", "prepared", "confirmed", "not_sent", "unconfirmed")

# Why a run stopped, in words for the person whose application it is.
WHY = {
    "bad_job": "The request to the form filler was not one it understands.",
    "browser": "No browser could be started here.",
    "broke": "The form filler hit an error.",
    "slow": "The form took too long.",
    "not_loaded": "The employer's page did not load.",
    "closed": "The posting is closed.",
    "moved": "The link leads somewhere else now.",
    "no_form": "There is no application form on the page.",
    "pages": "The form has more than one page.",
    "login": "The form wants a login.",
    "check": "A bot check appeared.",
    "hidden_check": "The form checks for bots, and sending such forms is not switched on.",
    "code": "The employer's site asked for a code it sent by email.",
    "no_code": "The employer's site asked for a code it sent by email, and it wasn't entered in time.",
    "wrong_code": "The employer's site didn't take the code from the email. Check that they haven't emailed you "
                  "a confirmation before you apply by hand.",
    "dead_code": "The employer's site takes no more codes for this application. Check that they haven't emailed you "
                 "a confirmation before you apply by hand.",
    "changed": "The form or the posting has changed since it was approved.",
    "unanswered": "The form asks something that has no approved answer.",
    "gone": "The form no longer asks something that was answered.",
    "no_option": "The answer is not one of the choices the form offers.",
    "two_options": "The form offers that choice twice.",
    "too_long": "An answer is longer than the form allows.",
    "file_type": "The form does not take that kind of file.",
    "upload": "A file could not be attached.",
    "not_supported": "The form has a kind of question the form filler cannot answer.",
    "not_held": "The form holds something other than the approved answers.",
    "no_go": "Nobody said to go ahead.",
    "covered": "The Submit button could not be pressed.",
    "refused": "The employer's form did not accept the application.",
    "no_answer": "The employer's site did not say whether it took the application.",
    "no_page": "The employer's site took the application but showed no confirmation page.",
}


@dataclass(frozen=True)
class Site:
    """One hiring system: where its forms are and what a run may reach."""
    name: str
    page: str                        # a form's address without its query; group 1 is the job's id
    submit: str                      # a POST here sends the application; {id} is the job's id
    confirmation: str                # added to the form's path once it is sent
    hosts: tuple[str, ...]           # the system itself
    refuse: tuple[str, ...] = ()     # though `hosts` covers it
    uploads: tuple[str, ...] = ()    # host/path the page sends a file to as it is attached
    checks: tuple[str, ...] = ()     # host/path of the bot checks its forms use
    dom: dict = field(default_factory=dict)
    about: str = "() => ({})"        # {company, title, place, check_off}


_REMIX_ABOUT = """() => {
  const data = Object.values(window.__remixContext?.state?.loaderData || {}).filter(Boolean);
  const job = data.map((d) => d.jobPost).find(Boolean) || {};
  const board = data.map((d) => d.boardConfiguration).find(Boolean) || {};
  return { company: String(job.company_name || ""), title: String(job.title || ""),
           place: String(job.job_post_location || ""),
           check_off: board.disable_captcha === true && !board.use_cloudflare_turnstile };
}"""

GREENHOUSE = Site(
    name="greenhouse",
    page=r"https://(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/[^/]+/jobs/(\d+)",
    submit=r"https://boards(?:\.eu)?\.greenhouse\.io/(?:.+/)?jobs/{id}",
    confirmation="/confirmation",
    hosts=("*.greenhouse.io",),
    refuse=("my.greenhouse.io",),    # its accounts' terms bar automated use
    uploads=("grnhse-*.amazonaws.com/*",),
    checks=("www.recaptcha.net/recaptcha/*", "www.google.com/recaptcha/*",
            "www.gstatic.com/recaptcha/*", "challenges.cloudflare.com/*"),
    dom={"form": "#application-form", "submit": 'button[type="submit"]',
         "posting": ".job__header, .job__description",
         "code": '[id^="security-input-"]', "codeBlock": ".email-verification",
         "files": '[role="group"][aria-labelledby^="upload-label-"]',
         "fileName": '[class*="upload__filename"]',
         "lookups": '#candidate-location, [id^="school--"], [id^="degree--"], [id^="discipline--"]'},
    about=_REMIX_ABOUT,
)
SITES = (GREENHOUSE,)


class Stop(Exception):
    """The run ends here, for a reason in WHY. `detail` is the questions it is about."""

    def __init__(self, why: str, detail=()):
        super().__init__(why)
        self.why, self.detail = why, list(detail)


def _like(host: str, patterns) -> bool:
    return any(fnmatch.fnmatchcase(host, p) for p in patterns)


def _fixed(question: dict) -> dict:
    """The question without what a look-up happens to offer first."""
    return {**question, "options": None} if question["lookup"] else question


def fingerprint(about: dict, words: list, questions: list[dict]) -> str:
    """The form, its choices and the posting as one value: another one is a form
    nobody has approved."""
    seen = [[about.get(k) for k in ("company", "title", "place")], words, [_fixed(q) for q in questions]]
    return hashlib.sha256(json.dumps(seen, sort_keys=True).encode()).hexdigest()


# ── answers ──────────────────────────────────────────────────────────────────

def _norm(text: str) -> str:
    """As form_fill.js's `norm`."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip()


def _fits(question: dict, answer) -> bool:
    """Whether the answer is of the kind the question takes."""
    if not isinstance(answer, dict):
        return False
    kind = question["kind"]
    if kind == "text":
        return isinstance(answer.get("text"), str) and bool(answer["text"].strip())
    if kind == "file":
        got = answer.get("file")
        return isinstance(got, dict) and all(isinstance(got.get(k), str) and got[k] for k in ("name", "type", "data"))
    if kind == "list" and "find" in answer:
        return bool(answer["find"]) and bool(answer.get("accept"))
    pick = answer.get("pick")
    return (kind in ("list", "choice") and isinstance(pick, list) and bool(pick)
            and all(isinstance(p, str) for p in pick) and (question["many"] or len(pick) == 1))


def _agrees(answer: dict, held: list) -> bool:
    """Whether the form holds the answer. A phone number may come back laid out
    another way, or without the country code it was given with."""
    if "text" in answer:
        want, got = answer["text"].replace("\r\n", "\n").strip(), "".join(held).replace("\r\n", "\n").strip()
        if want == got:
            return True
        if not all(re.fullmatch(r"\+?[\d\s().-]{7,}", v) for v in (want, got)):
            return False
        code = 3 if want.startswith("+") else 0
        want, got = (re.sub(r"\D", "", v) for v in (want, got))
        return len(got) >= 7 and want.endswith(got) and len(want) - len(got) <= code
    if "file" in answer:
        return held == [_norm(answer["file"]["name"])]
    if "find" in answer:
        return len(held) == 1 and held[0] in answer["accept"]
    return sorted(held) == sorted(answer["pick"])


# ── the run ──────────────────────────────────────────────────────────────────

class Run:
    def __init__(self, job: dict, sites, tell, lines: queue.Queue):
        self.job, self.tell, self.lines = job, tell, lines
        self.mode, self.url = job.get("mode"), str(job.get("url") or "").split("?")[0].split("#")[0].rstrip("/")
        self.answers, self.blank = job.get("answers") or {}, set(job.get("blank") or [])
        for site in sites:
            if found := re.fullmatch(site.page, self.url):
                self.site, self.id = site, found[1]
                break
        else:
            raise Stop("bad_job")
        if self.mode not in ("read", "prepare", "send") or (self.mode == "send" and not job.get("seen")):
            raise Stop("bad_job")
        self.page = self.pid = None
        self.page_url = self.url                 # where the link led
        self.cut = self.go = self.left = self.slow = False
        self.posts = 0                           # applications let through
        self.turns = 1                           # and how many may be: one more for each code
        self.refused = False                     # the employer said no to the last one
        self.code_to, self.code_until = "", 0.0
        self.clock, self.ends = None, 0.0
        self.reply = self.confirmation = None
        self.known: dict[str, dict] = {}         # every question met, by key
        self.added: list[dict] = []              # those that appeared as others were answered
        self.later: set[str] = set()             # answers that need the network

    # ── the network ──────────────────────────────────────────────────────────

    def _allowed(self, method: str, url: str) -> bool:
        parts = urlsplit(url)
        host, path = parts.hostname or "", f"{parts.hostname}{parts.path or '/'}"
        if self.cut or parts.scheme not in ("http", "https") or _like(host, self.site.refuse):
            return False
        if _like(path, self.site.checks):
            return True
        if _like(path, self.site.uploads):
            return self.mode == "send"
        if not _like(host, self.site.hosts):
            return False
        if method in ("GET", "HEAD", "OPTIONS"):
            return True
        if self.go and self.posts < self.turns and method == "POST" and self._sends(url):
            self.posts += 1
            self.refused = False
            return True
        return False

    def _sends(self, url: str) -> bool:
        return bool(re.fullmatch(self.site.submit.replace("{id}", self.id), url.split("?")[0]))

    def guard(self, session) -> None:
        """Put every request to `_allowed`: each step of a redirect too, and a worker's.
        Playwright's own routing sees only what a page asks for directly, and lets go
        of what it holds when this process dies."""
        def asked(event):
            request = event["request"]
            answer = (("Fetch.continueRequest", {}) if self._allowed(request["method"], request["url"])
                      else ("Fetch.failRequest", {"errorReason": "Aborted"}))
            try:
                session.send(answer[0], {"requestId": event["requestId"], **answer[1]})
            except Exception:
                pass                             # the page went while it was asking
        session.on("Fetch.requestPaused", asked)
        session.send("Fetch.enable", {})

    def _heard(self, response) -> None:
        request = response.request
        if request.method == "POST" and self._sends(request.url):
            self.reply = response
        elif (request.is_navigation_request() and request.frame == self.page.main_frame
              and urlsplit(request.url).path == urlsplit(self.page_url).path + self.site.confirmation):
            self.confirmation = response

    def _moved(self, frame) -> None:
        if self.known and (not self.posts or self.refused) and frame == self.page.main_frame:
            self.left = True

    # ── the page ─────────────────────────────────────────────────────────────

    def js(self, call: str, *args):
        return self.page.evaluate(f"([site, call, args]) => ({_engine()})(site)[call](...args)",
                                  [self.site.dom, call, list(args)])

    def open(self, browser) -> None:
        context = browser.new_context(viewport={"width": 1000, "height": 1400},
                                      accept_downloads=False, service_workers="block")
        context.set_default_timeout(20_000)
        context.route_web_socket("**/*", lambda socket: socket.close())
        self.context, self.page = context, context.new_page()
        self.page.on("response", self._heard)
        self.page.on("framenavigated", self._moved)
        try:
            got = self.page.goto(self.url, wait_until="domcontentloaded", timeout=30_000)
        except Exception as e:                   # aborted: `guard` refused where it was sent on to
            raise Stop("moved" if "ERR_ABORTED" in str(e) else "not_loaded") from None
        self.page_url = self.page.url.split("?")[0].split("#")[0].rstrip("/")
        if got is None or got.status in (404, 410):
            raise Stop("closed")
        if got.status >= 400:
            raise Stop("not_loaded")
        at = re.fullmatch(self.site.page, self.page_url)
        if not at or at[1] != self.id:
            raise Stop("closed")                 # sent on to the employer's list of jobs
        self._settle()

    def _settle(self) -> None:
        """Wait until the page has stopped changing. A form is often drawn before
        its code runs, and what is typed before that is lost."""
        end = time.monotonic() + 15
        while not self.js("ready") and time.monotonic() < end:
            self.page.wait_for_timeout(200)
        if not self.js("ready"):
            signs = self.js("signs")
            raise Stop("login" if signs["login"] else "check" if signs["check"] else "no_form")
        try:
            self.page.wait_for_load_state("networkidle", timeout=8_000)
        except Exception:
            pass                                 # a page that keeps talking is still a page
        last = None
        for _ in range(20):
            now = [self.js("words"), self.js("keys")]
            if now == last:
                return
            last = now
            self.page.wait_for_timeout(400)
        raise Stop("not_loaded")

    def _look(self, *, sending: bool = False) -> dict:
        """What stops a run whatever the answers are."""
        signs = self.js("signs")
        for why in ("login", "code", "check"):
            if signs[why] and not (why == "code" and self.turns > 1):    # which has been entered
                raise Stop(why)
        if sending and self.left:
            raise Stop("moved")
        return signs

    # ── filling it in ────────────────────────────────────────────────────────

    def ask(self) -> None:
        """Read the form and say what it asks."""
        signs = self._look()
        about, words, questions = self.page.evaluate(self.site.about), self.js("words"), self.js("read")
        if not questions:
            raise Stop("no_form")
        seen = fingerprint(about, words, questions)
        check = "off" if about.pop("check_off", False) and not signs["hidden"] else "hidden"
        self.known = {q["key"]: q for q in questions}
        self.tell("form", **about, check=check, words=words, questions=questions, seen=seen)
        if self.mode != "send":
            return
        if seen != self.job["seen"]:
            raise Stop("changed")
        if check != "off" and self.job.get("hidden_check") != "send":
            raise Stop("hidden_check")

    def _covered(self, questions: list[dict]) -> None:
        """Every one of these has an answer that fits, or may be left alone."""
        open_ = [q for q in questions if not (
            _fits(q, self.answers[q["key"]]) if q["key"] in self.answers
            else q["key"] in self.blank and not q["required"])]
        if open_:
            raise Stop("unanswered", open_)

    def _new(self) -> list[dict]:
        """The form's questions now. One met before must still ask the same, and one
        that has just appeared must be covered, and approved, too."""
        now = self.js("keys")
        for q in now:
            was = self.known.get(q["key"], q)
            if any(q[k] != was[k] for k in ("kind", "label", "hint", "max")) or q["options"] not in (None, was["options"]):
                raise Stop("changed", [q])
            if q["required"] and not was["required"]:
                self._covered([q])
        if new := [q["key"] for q in now if q["key"] not in self.known]:
            questions = self.js("read", new)
            self.known.update({q["key"]: q for q in questions})
            self.added += questions
            self._covered(questions)
            approved = [_fixed(q) for q in self.job.get("added") or []]
            if self.mode == "send" and (other := [q for q in questions if _fixed(q) not in approved]):
                raise Stop("changed", other)
        return now

    def fill(self) -> None:
        self._covered(list(self.known.values()))
        sending = self.mode == "send"
        if not sending:
            self.cut = True
            self.context.set_offline(True)
        done: set[str] = set()
        # Files first: some forms read a résumé and write over what they find.
        for wave in ("file", "rest"):
            for _ in range(6):
                now, before = self._new(), len(done)
                for q in now:
                    key, answer = q["key"], self.answers.get(q["key"])
                    if answer is None or key in done or key in self.later or (wave == "file") != ("file" in answer):
                        continue
                    if not sending and ("file" in answer or self.known[key]["lookup"]):
                        self.later.add(key)
                        continue
                    why = self.js("fill", key, answer)
                    if why == "disabled":        # until something else is ticked
                        continue
                    if why:
                        raise Stop(why, [q])
                    done.add(key)
                if len(done) == before:
                    break
            # For the page to act on what it was given, an attached résumé above all.
            self.page.wait_for_timeout(1_000 if wave == "file" and done else 200)
        if missing := set(self.answers) - done - self.later:
            raise Stop("gone", [self.known.get(k, {"key": k, "label": k}) for k in sorted(missing)])

    def check(self) -> dict:
        """What the form holds, which must be the answers and nothing else."""
        self._new()
        held = self.js("held")
        wrong = [self.known[key] for key in self.known if key not in self.later and not (
            _agrees(self.answers[key], held.get(key) or []) if key in self.answers else not held.get(key))]
        if wrong:
            raise Stop("not_held", wrong)
        return held

    def picture(self, selector: str = "") -> str:
        at = self.page.locator(selector).first if selector else self.page
        # The person's code is kept nowhere, so not in a picture either.
        code = self.page.locator(self.site.dom["code"])
        return base64.b64encode(at.screenshot(type="jpeg", quality=60, animations="disabled", mask=[code], mask_color="#999")).decode()

    # ── sending it ───────────────────────────────────────────────────────────

    def _told(self, end: float) -> str:
        """The caller's next line, or "" when there is none by `end` or nobody is there."""
        while time.monotonic() < end:
            try:
                return (self.lines.get_nowait() or "").strip()
            except queue.Empty:
                self.page.wait_for_timeout(50)
        return ""

    def send(self, words: list) -> dict:
        if self._told(time.monotonic() + HOLD_SECONDS) != "go":
            raise Stop("no_go")
        tries = CODE_TRIES if self.job.get("code") == "ask" else 0
        while True:
            self._press(words)
            try:
                return self._hear()
            except Stop as stop:
                if stop.why not in ("code", "wrong_code") or not self.refused or not tries:
                    raise
                tries -= 1
                self._enter_code(wrong=stop.why == "wrong_code")

    def _enter_code(self, *, wrong: bool) -> None:
        """Have the person give the code their email holds, type it in, and allow the
        application once more."""
        if not (length := self.js("codeLength")):
            raise Stop("code")                   # asked for in a way this doesn't know
        if not self.code_until:
            self.code_until = time.monotonic() + CODE_SECONDS
            self.give_time(self.ends - time.monotonic() + CODE_SECONDS)
        self.tell("code", to=self.code_to, length=length, wrong=wrong, seconds=int(self.code_until - time.monotonic()))
        if not (code := self._told(self.code_until)):
            raise Stop("no_code")
        if len(code) != length or not self.js("enterCode", code):
            raise Stop("wrong_code")
        # Not before `_press` has checked everything again: some pages send by themselves
        # once the last letter is in.
        self.go, self.turns, self.reply = False, self.posts + 1, None

    def _press(self, words: list) -> None:
        """Check everything again, and press Submit."""
        if self._look(sending=True)["hidden"] and self.job.get("hidden_check") != "send":
            raise Stop("hidden_check")
        if self.js("words") != words:
            raise Stop("changed")
        self.check()
        button = self.page.locator(f"{self.site.dom['form']} {self.site.dom['submit']}")
        if button.count() != 1:
            raise Stop("covered")
        if re.match(r"\s*(next|continue|save)\b", button.inner_text(), re.I):
            raise Stop("pages")
        self.go = True
        try:
            button.click(timeout=5_000, no_wait_after=True)
        except Exception:
            if self.posts < self.turns:
                raise Stop("covered") from None

    def _hear(self) -> dict:
        """Wait for the employer's answer. Raises Stop when it certainly said no."""
        pressed = time.monotonic()
        while (waited := time.monotonic() - pressed) < ANSWER_SECONDS:
            self.page.wait_for_timeout(100)
            if self.confirmation is not None and self.reply is not None:
                break
            if self.reply is not None and self.reply.status >= 400:
                self._said_no()
                break
            if self.posts < self.turns and waited > 1:
                signs = self._look()
                if signs["errors"]:
                    raise Stop("refused", [{"label": e} for e in signs["errors"]])
                if waited > ANSWER_SECONDS / 2:
                    raise Stop("covered")
        if self.confirmation is None or not self.confirmation.ok:
            took = self.reply is not None and self.reply.ok
            return {"outcome": UNCONFIRMED, "why": "no_page" if took else "no_answer",
                    "status": self.reply.status if self.reply is not None else 0, **self._shown()}
        return {"outcome": CONFIRMED, **self._shown()}

    def _shown(self) -> dict:
        """What the page says at the end, for the record and for a person to judge."""
        try:
            self.page.wait_for_load_state("load", timeout=10_000)
            return {"page": self.page.locator("body").inner_text()[:2000], "picture": self.picture()}
        except Exception:
            return {"page": "", "picture": ""}

    def _said_no(self) -> None:
        """Raises Stop when the employer certainly did not take it."""
        status = self.reply.status
        if status >= 500 or status in (408, 409):
            return                               # its own error, or "already have that": it may have it
        self.refused = True
        try:
            said = self.reply.json()
        except Exception:
            said = {}
        said = said if isinstance(said, dict) else {}
        code = str(said.get("code") or "")
        self.page.wait_for_timeout(500)          # for the page to say it too
        signs = self.js("signs")
        if code == "invalid-security-code":
            raise Stop("wrong_code")
        if code in ("expired-security-code", "security-code-error"):
            raise Stop("dead_code")
        # The boxes of an earlier try are still there, whatever this answer is about.
        if said.get("security_code_recipient") or signs["code"] and self.turns == 1:
            self.code_to = str(said.get("security_code_recipient") or "")[:200]
            raise Stop("code")
        if signs["check"] or code.startswith("captcha"):
            raise Stop("check")
        raise Stop("refused", [{"label": e} for e in signs["errors"]])

    # ── start to finish ──────────────────────────────────────────────────────

    def go_through(self, browser) -> dict:
        self.open(browser)
        self.ask()
        if self.mode == "read":
            return {"outcome": READ}
        self.fill()
        self._look()
        held = self.check()
        event = {"held": held, "later": sorted(self.later), "added": self.added,
                 "picture": self.picture(self.site.dom["form"])}
        if self.mode == "prepare":
            self.tell("held", **event)
            return {"outcome": PREPARED}
        words = self.js("words")
        self.tell("ready", **event)
        return self.send(words)

    def give_time(self, seconds: float) -> None:
        """The browser is killed this long from now."""
        def late():
            self.slow = True
            self.kill()
        if self.clock:
            self.clock.cancel()
        self.ends = time.monotonic() + seconds
        self.clock = threading.Timer(seconds, late)
        self.clock.daemon = True
        self.clock.start()

    def kill(self) -> None:
        """End the browser without letting the page know: closing it would run the
        page's own goodbye, which may send what was typed."""
        self.cut, self.go = True, False
        if self.pid:
            try:
                os.kill(self.pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            except OSError:
                pass


_engine_text = ""


def _engine() -> str:
    global _engine_text
    if not _engine_text:
        _engine_text = "\n".join(line for line in ENGINE.read_text(encoding="utf-8").splitlines()
                                 if not line.lstrip().startswith("//"))
    return _engine_text


# ── the browser ──────────────────────────────────────────────────────────────

_KEEP = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TZDIR", "LD_LIBRARY_PATH", "LOCALE_ARCHIVE",
         "FONTCONFIG_FILE", "FONTCONFIG_PATH", "SSL_CERT_FILE", "NIX_SSL_CERT_FILE",
         # Windows starts nothing without these, and Chrome is looked for in the last ones.
         "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS",
         "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "LOCALAPPDATA"}


def own_environment(env, folder: str) -> dict[str, str]:
    """What the browser is given of the caller's environment: enough to start, and
    a home and temporary folder that go when the run does, unless it is killed outright."""
    kept = {k: v for k, v in env.items() if k.upper() in _KEEP or k.upper().startswith("PLAYWRIGHT_")}
    return {**kept, "HOME": folder, "TMPDIR": folder, "TEMP": folder, "TMP": folder}


def launch_options(site: Site) -> dict:
    """The browser as it comes, with its own sandbox on and no address book but the
    site's. Nothing here may hide that it is automated."""
    reach = [*site.hosts, *(at.split("/")[0] for at in (*site.uploads, *site.checks))]
    rules = ", ".join(["MAP * ~NOTFOUND", *(f"EXCLUDE {h}" for h in dict.fromkeys(reach))])
    found = resolve_chromium()
    return {"headless": True, "chromium_sandbox": True, "args": [f"--host-resolver-rules={rules}"],
            **({"executable_path": found} if found else {"channel": "chrome"})}


def _browse(run: Run) -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise Stop("browser") from None
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(**launch_options(run.site))
            session = browser.new_browser_cdp_session()
            run.pid = next(p["id"] for p in session.send("SystemInfo.getProcessInfo")["processInfo"]
                           if p["type"] == "browser")
            run.guard(session)
        except Exception as e:
            # Nothing of the application is in the browser yet, so its words are safe to show.
            said = str(e).splitlines() or [""]
            for line in [said[0], *(s for s in said[1:] if "sandbox" in s and "--" not in s)][:3]:
                print(f"[form] browser: {line.strip()[:300]}", file=sys.stderr)
            raise Stop("browser") from None

        run.give_time(MAX_SECONDS)
        try:
            return run.go_through(browser)
        finally:
            run.clock.cancel()
            run.kill()


def _finish(run: Run | None, error: Exception) -> dict:
    """What an error means for the application. Once it was let through nobody here
    can say it was not received, unless the employer's own answer said so."""
    why, detail = (error.why, error.detail) if isinstance(error, Stop) else ("broke", [])
    if not isinstance(error, Stop):
        print(f"[form] {type(error).__name__}", file=sys.stderr)
        if run is not None and (run.slow or run.left):
            why = "slow" if run.slow else "moved"
    if run is not None and run.posts and not run.refused:
        return {"outcome": UNCONFIRMED, "why": "no_answer"}
    return {"outcome": NOT_SENT, "why": why, "detail": detail}


def main(sites=SITES) -> int:
    # The browser and Playwright's own helper inherit this process's environment. The
    # name is short because Chrome puts a socket in here, whose whole path has a limit.
    with tempfile.TemporaryDirectory(prefix="mf-", ignore_cleanup_errors=True) as folder:
        kept = own_environment(os.environ, folder)
        if found := resolve_chromium():          # looked for under the home that is about to go
            kept["PLAYWRIGHT_CHROMIUM_PATH"] = found
        os.environ.clear()
        os.environ.update(kept)
        tempfile.tempdir = folder

        def tell(event: str, **what) -> None:
            print(json.dumps({"event": event, **what}))

        lines: queue.Queue = queue.Queue()
        sys.stdin.reconfigure(encoding="utf-8", errors="strict")

        def listen():
            # Not text, or a connection that was closed on something unread. A line
            # over the limit comes in pieces, which are no job.
            with contextlib.suppress(OSError, ValueError):
                while line := sys.stdin.readline(JOB_LIMIT):
                    lines.put(line)
            lines.put(None)
        threading.Thread(target=listen, daemon=True).start()

        run = None

        def stopped(*_):
            if run is not None:
                run.kill()
            raise SystemExit(143)
        signal.signal(signal.SIGTERM, stopped)
        try:
            tell("hello", protocol=PROTOCOL)
            try:
                job = json.loads(lines.get(timeout=JOB_SECONDS) or "")
            except (ValueError, queue.Empty):
                job = None
            if not isinstance(job, dict):
                raise Stop("bad_job")
            run = Run(job, sites, tell, lines)
            result = _browse(run)
        except Exception as error:               # noqa: BLE001 - every end is reported
            result = _finish(run, error)
        try:
            tell("done", **result)
        except OSError:                          # nobody is listening any more, which Python would try once more
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return 0


if __name__ == "__main__":
    line_buffer_stdout()
    sys.exit(main())
