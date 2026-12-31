"""Contract test for the career-ops Map: the real `scan.mjs` and `fetch-jd.mjs`,
driven through `pipeline.career_ops_map` with their network replaced.

The unit tests (test_career_ops_map.py) stand in for career-ops. This is what
holds that stand-in to the checkout, and it carries the promise the Setup page
makes: what one search sends is the titles, a country, a date and a page size,
and nothing else. No test here or there reaches the Map's server; node starts
with `fetch` swapped for one that answers from a file and logs what was sent."""

import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pipeline import career_ops_map as cmap
from pipeline.tracker_layout import career_ops_dir

CAREER_OPS = career_ops_dir().resolve()


def _runnable() -> bool:
    if shutil.which("node") is None or not (CAREER_OPS / "lib" / "career-ops-index.mjs").exists():
        return False
    try:
        return subprocess.run(["node", "-e", "require.resolve('js-yaml')"], cwd=str(CAREER_OPS),
                              capture_output=True, timeout=15).returncode == 0
    except Exception:       # at module scope, so anything raised fails the whole suite
        return False


pytestmark = pytest.mark.skipif(
    not _runnable(), reason=f"needs node and a career-ops with the Map and its npm deps at {CAREER_OPS}")

NOW = datetime.now(timezone.utc)
BUILT, POSTED = (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), (NOW - timedelta(days=3)).date().isoformat()

STUB = """
import { readFileSync, appendFileSync } from 'node:fs';
const plan = JSON.parse(readFileSync(process.env.MILLHAND_TEST_PLAN, 'utf-8'));
globalThis.fetch = async (url, opts = {}) => {
  appendFileSync(process.env.MILLHAND_TEST_PLAN + '.log',
    JSON.stringify({ url: String(url), headers: opts.headers, body: opts.body }) + '\\n');
  if (!opts.body) {
    const page = plan.html[String(url)];
    return new Response(page ?? 'gone', { status: page ? 200 : 404, headers: { 'content-type': 'text/html' } });
  }
  const { arguments: args } = JSON.parse(opts.body).params;
  if (plan.status) return new Response('no', { status: plan.status });
  const result = { ...(plan.pages[args.query] ?? { results: [] }), catalog: { built_at: plan.built } };
  return new Response(JSON.stringify({ jsonrpc: '2.0', id: 1, result: { structuredContent: result } }),
    { status: 200, headers: { 'content-type': 'application/json' } });
};
"""


@pytest.fixture
def server(tmp_path, monkeypatch):
    """Call with a plan; returns a function giving the requests made so far."""
    def install(**plan):
        stub, path = tmp_path / "stub.mjs", tmp_path / "plan.json"
        stub.write_text(STUB, encoding="utf-8")
        path.write_text(json.dumps({"pages": {}, "html": {}, "built": BUILT, **plan}), encoding="utf-8")
        monkeypatch.setenv("NODE_OPTIONS", f"--import {stub.as_uri()}")
        monkeypatch.setenv("MILLHAND_TEST_PLAN", str(path))
        log = Path(f"{path}.log")
        return lambda: [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return install


def card(n, title, company, *locations, **more):
    url = f"https://jobs.example.com/{n}"
    return {"id": str(n), "title": title, "url": url, "employer": {"name": company},
            "locations": list(locations), "posted_on": POSTED, **more}


def test_every_posting_keeps_its_own_link_and_town(server):
    """career-ops merges one employer's same-titled postings into the first one's
    link. Read that way, a Dallas job would open the Waterloo posting."""
    server(pages={"patient* access*": {"results": [
        card(1, "Patient Access Rep", "Trinity Health", "Waterloo, Iowa, 50702"),
        card(2, "Patient Access Rep", "Trinity Health", "Dallas, TX, United States"),
        card(3, "Patient Access Rep", "Trinity Health", "Plano, TX"),
        card(4, "Patient Access Lead", "Acme", workplace="remote", countries=["US"]),
        card(5, "Patient Access Clerk", "Acme"),
    ]}})
    cards, progress = cmap._scan(CAREER_OPS, ["patient access"], "US", {})
    assert {c["url"][-1]: c["location"] for c in cards if c["location"]} == {
        "1": "Waterloo, Iowa, 50702", "2": "Dallas, TX, United States", "3": "Plano, TX"}
    assert {c["url"][-1] for c in cards if c["remote"]} == {"4"}
    assert len(cards) == 5
    assert {c["posted"] for c in cards} == {POSTED}
    assert progress["searches"], "where the scan got to is what the next run starts from"


def test_only_the_titles_a_country_a_date_and_a_page_size_are_sent(server, monkeypatch):
    monkeypatch.setenv("CAREER_OPS_PROFILE", "/home/someone/profile.yml")
    sent = server()
    cmap._scan(CAREER_OPS, ["patient access", "RN"], "US", {})
    asked = [json.loads(r["body"])["params"]["arguments"] for r in sent()]
    assert sorted(a["query"] for a in asked) == ["RN", "patient* access*"]
    for a in asked:
        assert set(a) == {"query", "first_seen_since", "limit", "candidate_country"}
        assert a["candidate_country"] == "US"
    assert "someone" not in json.dumps(sent())


def test_the_next_scan_carries_on_from_the_last(server):
    sent = server()
    _, progress = cmap._scan(CAREER_OPS, ["patient access"], "US", {})
    cmap._scan(CAREER_OPS, ["patient access"], "US", progress)
    first, second = (json.loads(r["body"])["params"]["arguments"]["first_seen_since"] for r in sent())
    assert second == BUILT > first


def test_a_server_that_refuses_is_said_and_nothing_is_kept(server):
    server(status=503)
    with pytest.raises(cmap.MapUnavailable):
        cmap._scan(CAREER_OPS, ["patient access"], "US", {})


def test_each_country_is_one_career_ops_narrows_by():
    """A name it reads as two codes ("United Kingdom", "Germany", "France") sends
    no country at all, and the 200 results a search returns become the world's."""
    filters = {code: cmap._portals(["nurse"], code)["location_filter"] for code in
               "US CA GB IE AU NZ IN DE FR NL ES IT MX BR SG CH SE PL".split()}
    script = ("import('./lib/career-ops-index.mjs').then((m) => console.log(JSON.stringify("
              "Object.fromEntries(Object.entries(JSON.parse(process.argv[1]))"
              ".map(([code, f]) => [code, m.candidateCountryFromLocation(f)])))))")
    done = subprocess.run(["node", "-e", script, json.dumps(filters)], cwd=str(CAREER_OPS),
                          capture_output=True, encoding="utf-8", timeout=30)
    assert json.loads(done.stdout) == {code: code for code in filters}, done.stderr


def _page(**more):
    posting = {"@context": "https://schema.org", "@type": "JobPosting", "title": "Patient Access Rep",
               "description": "<p>" + "Greets patients and verifies insurance. " * 20 + "</p>",
               "hiringOrganization": {"@type": "Organization", "name": "Trinity"}, **more}
    return f'<html><body><script type="application/ld+json">{json.dumps(posting)}</script></body></html>'


def test_a_description_is_read_from_the_employers_page(server):
    # An address, not a name: career-ops looks the name up before it fetches.
    site = "https://93.184.216.34"
    server(html={f"{site}/1": _page(),
                 f"{site}/2": _page(validThrough="2020-01-01"),
                 f"{site}/3": "<html><body><div id=app></div></body></html>",
                 f"{site}/jobs/4.html": _page(url=f"{site}/jobs/4.html")})
    read = {n: cmap._read(f"{site}/{n}", CAREER_OPS) for n in (1, 2, 3, "jobs/4.html")}
    assert read[1][0] == "active" and "verifies insurance" in read[1][2]
    assert read[2][0] == "expired" and "validThrough" in read[2][1]
    assert read[3][0] == "throttled" and read[3][2] == ""
    assert read["jobs/4.html"][0] == "active", "what _page_url turns an isolved link into"
