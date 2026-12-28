"""Contract test for the employer lookup: the real `confirm-at-employer.mjs` and its
readers, driven through `pipeline.employer_posting` with their network replaced.

It holds what the unit tests stand in for: the exports employer_lookup.mjs imports,
the verdict and match words `decide` reads, and that one title listed for several
places comes back once for each. No test here reaches the network."""

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import employer_posting as ep
from pipeline.tracker_layout import career_ops_dir

CAREER_OPS = career_ops_dir().resolve()


def _runnable() -> bool:
    if shutil.which("node") is None or not (CAREER_OPS / "confirm-at-employer.mjs").exists():
        return False
    try:
        return subprocess.run(["node", "-e", "require.resolve('js-yaml')"], cwd=str(CAREER_OPS),
                              capture_output=True, timeout=15).returncode == 0
    except Exception:       # at module scope, so anything raised fails the whole suite
        return False


pytestmark = pytest.mark.skipif(
    not _runnable(), reason=f"needs node and a career-ops with confirm-at-employer at {CAREER_OPS}")

# The first plan entry a request's URL holds answers it; anything else is a 404.
STUB = """
import { readFileSync, appendFileSync } from 'node:fs';
const plan = JSON.parse(readFileSync(process.env.MILLHAND_TEST_PLAN, 'utf-8'));
globalThis.fetch = async (url, opts = {}) => {
  appendFileSync(process.env.MILLHAND_TEST_PLAN + '.log', String(url) + '\\n');
  const hit = plan.find((p) => String(url).includes(p.at));
  if (hit?.to) return new Response(null, { status: 302, headers: { location: hit.to } });
  return new Response(hit ? (hit.json ? JSON.stringify(hit.json) : hit.html) : 'gone',
    { status: hit ? 200 : 404, headers: { 'content-type': hit?.json ? 'application/json' : 'text/html' } });
};
"""

TEXT = " ".join(f"We need someone who can keep system {n} running and explain it to people." for n in range(30))


@pytest.fixture
def ask(tmp_path, monkeypatch):
    def install(plan, link="", company="Acme Robotics", role="Support Engineer"):
        stub, path = tmp_path / "stub.mjs", tmp_path / "plan.json"
        stub.write_text(STUB, encoding="utf-8")
        path.write_text(json.dumps(plan), encoding="utf-8")
        monkeypatch.setenv("NODE_OPTIONS", f"--import {stub.as_uri()}")
        monkeypatch.setenv("MILLHAND_TEST_PLAN", str(path))
        job = SimpleNamespace(url="https://www.linkedin.com/jobs/view/4123456789",
                              company=company, role=role)
        answer = ep._ask(CAREER_OPS, [job], {job.url: link} if link else {})
        log = Path(f"{path}.log")
        return answer[0], log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return install


def greenhouse(*jobs):
    """The answers Greenhouse's public API gives for a board of `jobs`: (id, title, place)."""
    def one(n, title, place):
        return {"id": n, "title": title, "location": {"name": place}, "content": f"<p>{TEXT}</p>",
                "absolute_url": f"https://job-boards.greenhouse.io/acmerobotics/jobs/{n}",
                "updated_at": "2026-12-20T00:00:00Z", "first_published": "2026-12-20T00:00:00Z"}
    return [{"at": f"boards/acmerobotics/jobs/{n}", "json": one(n, t, p)} for n, t, p in jobs] + [
        {"at": "greenhouse.io/v1/boards/acmerobotics/jobs", "json": {"jobs": [one(*j) for j in jobs]}},
        {"at": "greenhouse.io/v1/boards/acmerobotics", "json": {"name": "Acme Robotics"}}]


def test_a_title_listed_for_two_countries_comes_back_twice(ask):
    answer, _ = ask(greenhouse((11, "Support Engineer", "Remote Canada"), (12, "Support Engineer", "Remote US"),
                               (13, "Sales Lead", "Remote US")))
    assert (answer["verdict"], answer["match"]) == ("found", "exact")
    assert {(j["url"][-2:], j["title"], j["location"]) for j in answer["jobs"]} == {
        ("11", "Support Engineer", "Remote Canada"), ("12", "Support Engineer", "Remote US")}
    assert all(ep.shared_text(TEXT, j["text"]) > ep.SAME_TEXT for j in answer["jobs"])


def test_a_board_without_the_role_says_so(ask):
    answer, _ = ask(greenhouse((13, "Sales Lead", "Remote US")))
    assert answer["verdict"] == "board_without_role"
    assert ep.decide("Support Engineer", TEXT, answer).status == ep.NOT_LISTED


def test_no_board_is_not_found(ask):
    answer, _ = ask([])
    assert ep.decide("Support Engineer", TEXT, answer).status == ep.NOT_FOUND


def test_the_employer_link_a_posting_gives_is_followed_and_its_board_is_not_read(ask):
    answer, asked = ask(
        [{"at": "grnh.se/abc", "to": "https://job-boards.greenhouse.io/acmerobotics/jobs/12"},
         *greenhouse((12, "Support Engineer", "Remote US"))], link="https://grnh.se/abc")
    assert (answer["verdict"], answer["match"], len(answer["jobs"])) == ("found", "origin", 1)
    assert not [u for u in asked if u.rstrip("/").endswith("acmerobotics/jobs")]
    posting = ep.decide("Support Engineer", TEXT, answer)
    assert (posting.status, posting.url) == (
        ep.CONFIRMED, "https://job-boards.greenhouse.io/acmerobotics/jobs/12")


def test_nothing_of_the_posting_is_run_as_a_command(ask, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    answer, _ = ask([], company="'; touch pwned; '", role="$(touch pwned)")
    assert answer["verdict"]
    assert not list(tmp_path.rglob("pwned"))
