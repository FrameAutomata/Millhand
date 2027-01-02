"""A made-up employer's site for tests/test_form_runner.py: it takes applications,
counts them, and remembers every request. Nothing in it is a real employer's.

`practice.job(...)` puts up a posting that behaves as asked and returns its
address; the page's own habits are in practice_employer.html."""
from __future__ import annotations

import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:                    # started by path, as `start` does
    sys.path.insert(0, str(ROOT))

from pipeline import form_runner  # noqa: E402

# Read at import: a conftest fixture hides the machine's browsers from each test.
BROWSER_ENV = {name: value for name, value in os.environ.items() if name.startswith("PLAYWRIGHT_")}
PAGE = Path(__file__).with_name("practice_employer.html")
PLACES = ["Springfield, Illinois, United States", "Springfield, Missouri, United States"]

QUESTIONS = [
    {"key": "first_name", "type": "text", "label": "First Name", "required": True},
    {"key": "email", "type": "text", "label": "Email", "required": True},
    {"key": "country", "type": "list", "label": "Country", "required": True,
     "options": ["United States +1", "Canada +1"], "shows": {"United States +1": "+1", "Canada +1": "+1"}},
    {"key": "phone", "type": "tel", "label": "Phone"},
    {"key": "website", "type": "text", "label": "Website", "trap": True},
    {"key": "resume", "type": "file", "label": "Resume/CV", "required": True},
    {"key": "candidate-location", "type": "lookup", "label": "Location (City)", "required": True},
    {"key": "question_1", "type": "list", "label": "Are you authorized to work here?", "required": True,
     "options": ["Yes", "No"], "hint": "Without sponsorship"},
    {"key": "question_2[]", "type": "list", "label": "Which tools have you used?", "many": True,
     "options": ["Python", "Go", "Rust"]},
    {"key": "question_3", "type": "textarea", "label": "Why Globex?", "hint": "Up to 200 words"},
    {"key": "keep", "type": "tick", "label": "", "after": "consent", "options": ["Globex may keep it for a year."]},
    {"key": "consent", "type": "tick", "label": "", "required": True,
     "options": ["I agree to let Globex store my data."]},
]


def site(port: int) -> form_runner.Site:
    """The practice site as the runner knows a hiring system: Greenhouse's page
    layout, and like it a host each for the page, the application and the files."""
    return replace(form_runner.GREENHOUSE, name="practice",
                   page=rf"http://jobs\.localhost:{port}/[^/]+/jobs/(\d+)",
                   submit=rf"http://boards\.localhost:{port}/send/jobs/{{id}}",
                   hosts=("*.localhost",), refuse=("my.localhost",),
                   uploads=("files.localhost/upload",), checks=("check.localhost/recaptcha/*",))


class Practice:
    def __init__(self):
        practice = self
        self.jobs: dict[str, dict] = {}
        self.sent: list[tuple[str, dict]] = []       # (job id, application)
        self.taken: list[str] = []                   # the job ids of those it accepted
        self.requests: list[tuple[str, str, bytes]] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                practice.requests.append(("GET", self.path, b""))
                practice.answer(self, urlsplit(self.path).path)

            def do_OPTIONS(self):                # asked before a POST to another host
                self.send_response(204)
                self.end_headers()

            def end_headers(self):
                self.send_header("access-control-allow-origin", "*")
                self.send_header("access-control-allow-headers", "*")
                super().end_headers()

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                practice.requests.append(("POST", self.path, body))
                practice.take(self, body)

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.site = site(self.port)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def job(self, *, questions=None, more=(), **how) -> str:
        at = str(1000 + len(self.jobs))
        self.jobs[at] = {"id": at, "title": "Data Engineer", "posting": "Globex moves data.", "check": "off",
                         "questions": [*(questions or QUESTIONS), *more], **how}
        return f"http://jobs.localhost:{self.port}/globex/jobs/{at}"

    def applications(self, url: str) -> list[dict]:
        return [body for at, body in self.sent if at == url.rsplit("/", 1)[1]]

    # ── what the site does ───────────────────────────────────────────────────

    def answer(self, request, path: str) -> None:
        def reply(status, body="", kind="text/html; charset=utf-8", **headers):
            request.send_response(status)
            for name, value in {"content-type": kind, "content-length": str(len(body.encode())), **headers}.items():
                request.send_header(name, value)
            request.end_headers()
            request.wfile.write(body.encode())

        if path == "/places":
            return reply(200, json.dumps(PLACES), "application/json")
        if path.startswith("/recaptcha/"):
            return reply(200, "<p>Select all the traffic lights</p>")
        at = re.fullmatch(r"/globex/jobs/(\d+)(/confirmation)?", path)
        how = self.jobs.get(at[1]) if at else None
        if path == "/globex":
            return reply(200, "<h1>Jobs at Globex</h1>")
        if how is None:
            return reply(404, "Not here")
        if at[2]:
            return reply(how.get("confirms", 200), "<h1>Thank you for applying to Globex</h1>")
        if to := how.get("redirect"):
            return reply(302, location=to)
        return reply(200, PAGE.read_text(encoding="utf-8").replace("/*HOW*/null", json.dumps(how)))

    def take(self, request, body: bytes) -> None:
        status, said = 200, {}
        if at := re.fullmatch(r"/send/jobs/(\d+)", request.path):
            self.sent.append((at[1], json.loads(body)))
            says = self.jobs[at[1]].get("says", (200, {}))
            code, given = self.jobs[at[1]].get("code"), json.loads(body).get("security_code")
            if code and given is None:
                status, said = 428, {"code": "captcha-failed", "security_code_recipient": "a***@example.com"}
            elif code and given != code:
                status, said = 422, {"code": self.jobs[at[1]].get("dead", "invalid-security-code"), "message": "No."}
            elif says == "nothing":              # the line goes dead
                request.connection.close()
                return
            else:
                status, said = says
            if status < 300:
                self.taken.append(at[1])
            if status == 303:
                request.send_response(status)
                request.send_header("location", f"http://jobs.localhost:{self.port}" + said.replace("{id}", at[1]))
                request.send_header("content-length", "0")
                return request.end_headers()
        data = json.dumps(said).encode()
        request.send_response(status)
        request.send_header("content-type", "application/json")
        request.send_header("content-length", str(len(data)))
        request.end_headers()
        request.wfile.write(data)


def start(practice: Practice, *, answer_seconds: int = form_runner.ANSWER_SECONDS,
          code_seconds: int = form_runner.CODE_SECONDS, **popen) -> subprocess.Popen:
    """The runner as a process of its own, as it will always be run, knowing only
    the practice site."""
    return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(practice.port), str(answer_seconds), str(code_seconds)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", cwd=str(ROOT), env={**os.environ, **BROWSER_ENV}, **popen)


def run(practice: Practice, job: dict, *, say: str | None = "go", ready=None, codes=(), **how):
    """One job through the runner. Returns (events by name, stderr). `say` answers
    `ready`; None hangs up instead. `ready` is called first. Each of `codes` answers one
    time it asks for one, and then it is hung up on; None says nothing and waits."""
    process = start(practice, **how)
    events, codes = {"codes": []}, list(codes)
    try:
        process.stdin.write(json.dumps(job) + "\n")
        process.stdin.flush()
        for line in process.stdout:
            event = json.loads(line)
            name = event.pop("event")
            events[name] = event
            if name == "ready" and ready:
                ready()
            if name == "code":
                events["codes"].append(event)
                say = codes.pop(0) if codes else ""
            if name in ("ready", "code") and say is not None:
                if say:
                    process.stdin.write(say + "\n")
                    process.stdin.flush()
                if not codes:
                    process.stdin.close()
            elif name == "ready":
                process.stdin.close()
        errors = process.stderr.read()
        process.wait(timeout=20)
    finally:
        process.kill()
    time.sleep(0.2)                              # for anything still on its way
    return events, errors


if __name__ == "__main__":
    form_runner.line_buffer_stdout()
    form_runner.ANSWER_SECONDS = int(sys.argv[2])
    form_runner.CODE_SECONDS = int(sys.argv[3]) if sys.argv[3:] else form_runner.CODE_SECONDS
    sys.exit(form_runner.main(sites=(site(int(sys.argv[1])),)))
