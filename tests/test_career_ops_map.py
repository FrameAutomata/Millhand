"""pipeline.career_ops_map: the career-ops Map as a third, off-by-default source.

career-ops itself is stood in for here (`_scan`, or `subprocess.run` for the
description reader); test_career_ops_map_contract.py holds that to the real
scripts. Nothing in either file reaches the Map's server."""

import json
import subprocess
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from pipeline import bridge, career_ops_map as cmap, scrape, screen
from pipeline.rowio import read_rows, write_rows

TODAY = date(2026, 12, 25)
DALLAS = {"name": "Dallas, TX", "search_terms": ["patient access rep"], "location": "Dallas, TX",
          "country_indeed": "USA", "distance": 50, "hours_old": 24, "results_wanted": 100}
REMOTE = {"name": "US Remote", "search_terms": ["patient access rep"], "location": "United States",
          "country_indeed": "USA", "is_remote": True}
CFG = {cmap.KEY: {"enabled": True}, "filter": {"target_titles": ["patient access"]}}


def card(n, company="Trinity Health", location="Plano, TX", title="Patient Access Rep",
         posted="2026-12-24", remote=False):
    return {"url": f"https://jobs.example.com/{n}", "title": title, "company": company,
            "location": location, "posted": posted, "remote": remote, "country": "US"}


@pytest.fixture
def career_ops(tmp_path):
    root = tmp_path / "career-ops"
    for path in ("scan.mjs", "lib/career-ops-index.mjs", "data/.keep"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).touch()
    return root


@pytest.fixture
def the_map(monkeypatch):
    """Call with the postings the next scans return; `.calls` is what was asked."""
    monkeypatch.setattr(cmap.shutil, "which", lambda name: "/usr/bin/node")
    fake = SimpleNamespace(calls=[], cards=[])

    def scan(career_ops, wanted, code, index):
        fake.calls.append((wanted, code, index))
        if isinstance(fake.cards, Exception):
            raise fake.cards
        cards, fake.cards = fake.cards, []      # the Map gives a posting once
        return cards, {"scans": index.get("scans", 0) + 1}
    monkeypatch.setattr(cmap, "_scan", scan)
    return fake


def run(career_ops, passes=(DALLAS,), cfg=CFG, found=(), today=TODAY):
    rows = cmap.search(cfg, list(passes), career_ops, list(found), today=today)
    return [int(r["job_url"].rsplit("/", 1)[1]) for r in rows]


# ── Off unless someone turned it on ──────────────────────────────────────────

@pytest.mark.parametrize("section", [None, {}, {"enabled": False}, {"enabled": "false"},
                                     {"enabled": None}, {"enabled": "maybe"}, "on", True, []])
def test_off_unless_plainly_on(section, career_ops, the_map):
    cfg = {**CFG, cmap.KEY: section}
    assert not cmap.enabled(cfg)
    assert run(career_ops, cfg=cfg) == [] and the_map.calls == []


@pytest.mark.parametrize("value", [True, "true", "Yes", "on"])
def test_on(value):
    assert cmap.enabled({cmap.KEY: {"enabled": value}})


# ── The three fixes the trial search asked for ───────────────────────────────

def test_only_jobs_where_the_pass_looks_are_used(career_ops, the_map, capsys):
    the_map.cards = [card(1), card(2, location="Greenville, NC"), card(3, location="Addison, Texas"),
                     card(4, location=""), card(5, location="Tulsa, OK; Fort Worth, TX")]
    assert sorted(run(career_ops)) == [1, 3, 5]
    said = capsys.readouterr().out
    assert "read 5 posting(s): 3 where you search, 1 elsewhere, 1 with no place" in said
    assert "https://jobs.example.com/4" in said, "one it could not place is named, not just counted"


def test_a_remote_pass_takes_remote_jobs_and_no_others(career_ops, the_map):
    cards = [card(1), card(2, location="Remote", remote=True), card(3, location="Austin, TX", remote=True)]
    the_map.cards = cards
    rows = cmap.search(CFG, [REMOTE, DALLAS], career_ops, [], today=TODAY)
    by_url = {r["job_url"][-1]: (r["is_remote"], r["remote_pass"]) for r in rows}
    assert by_url == {"1": (False, False), "2": (True, True), "3": (True, True)}


def test_one_employer_cannot_crowd_out_the_rest(career_ops, the_map, capsys):
    the_map.cards = [card(n, "Mayo Clinic") for n in range(10, 22)] + [card(1, "Small Clinic", posted="2026-12-20")]
    first = run(career_ops)
    assert len(first) == 6 and 1 in first
    assert "7 more wait for the next runs (at most 5 per employer each run): Mayo Clinic 7" in capsys.readouterr().out
    second = run(career_ops)            # the Map returns nothing new, and they still come
    assert len(set(second) - set(first)) == 5
    assert set(range(10, 22)) <= set(first) | set(second) | set(run(career_ops))


def test_the_employers_posting_date_decides(career_ops, the_map):
    the_map.cards = [card(1), card(2, posted="2026-12-18"), card(3, posted="2026-12-17"),
                     card(4, posted="2026-09-04"), card(5, posted="")]
    assert sorted(run(career_ops)) == [1, 2, 5]


def test_a_longer_search_reaches_further_back(career_ops, the_map):
    the_map.cards = [card(1, posted="2026-12-05"), card(2, posted="2026-11-20")]
    assert run(career_ops, [{**DALLAS, "hours_old": 24 * 21}]) == [1]


# ── How many only the Map found ──────────────────────────────────────────────

def test_the_maps_own_jobs_are_counted_and_go_first(career_ops, the_map, capsys):
    (career_ops / "data" / "applications.md").write_text(
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|---|---|---|---|---|---|---|---|\n"
        "| 1 | 2026-12-01 | Acme | Patient Access Rep | 4.0/5 | Evaluated | ❌ | - | - |\n", encoding="utf-8")
    the_map.cards = [card(1, "Trinity Health"), card(2, "ACME"), card(3, "Parkland", posted="2026-12-20")]
    found = [{"company": "Trinity Health", "title": "Patient access rep"}, {"company": None, "title": None}]
    assert run(career_ops, found=found)[0] == 3
    assert "using 3 job(s), 1 of them not among" in capsys.readouterr().out
    assert cmap.load(career_ops)["last"]["only_here"] == 1


def test_the_digest_says_so_for_this_run_only(career_ops, the_map):
    from datetime import datetime
    before = datetime.now().timestamp() - 5
    assert cmap.summary(career_ops, before) == ""
    the_map.cards = [card(1), card(2, "Parkland")]
    run(career_ops)
    assert cmap.summary(career_ops, before) == (
        "career-ops Map: 2 jobs, 2 not on LinkedIn, Indeed or your board")
    assert cmap.summary(career_ops, before + 3600) == ""       # an earlier run's, from the cache
    assert cmap.summary(career_ops, None) == ""


# ── Nothing waits forever, and nothing is offered twice for good ─────────────

def test_a_job_already_queued_is_not_offered_again(career_ops, the_map):
    the_map.cards = [card(1), card(2, "Parkland")]
    assert sorted(run(career_ops)) == [1, 2]
    bridge.append_to_scan_history(career_ops, [{"url": card(1)["url"], "title": "t", "company": "c"}], "2026-12-25")
    assert run(career_ops) == [2]


def test_an_unreadable_job_is_tried_three_times_then_named(career_ops, the_map, monkeypatch, capsys):
    monkeypatch.setattr(cmap, "_read", lambda url, career_ops: ("throttled", "no description", ""))
    the_map.cards = [card(1)]
    for _ in range(3):
        rows = cmap.search(CFG, [DALLAS], career_ops, [], today=TODAY)
        assert len(rows) == 1
        list(cmap.classify_each(rows, career_ops))
    capsys.readouterr()
    assert run(career_ops) == []
    said = capsys.readouterr().out
    assert "gave up on 1 job(s)" in said and "https://jobs.example.com/1" in said
    assert cmap.load(career_ops)["pool"] == {}


def test_a_new_place_starts_the_search_over(career_ops, the_map):
    run(career_ops), run(career_ops)
    assert [index for _, _, index in the_map.calls] == [{}, {"scans": 1}]
    run(career_ops, [{**DALLAS, "location": "Tulsa, OK"}])
    assert the_map.calls[-1][2] == {}


# ── A failure costs the Map's jobs and nothing else ──────────────────────────

def test_a_failed_scan_still_offers_what_is_waiting(career_ops, the_map, capsys):
    the_map.cards = [card(n) for n in range(1, 8)]
    first = run(career_ops)
    the_map.cards = cmap.MapUnavailable("the server is busy")
    assert set(run(career_ops)) - set(first) == set(range(1, 8)) - set(first)
    assert "not searched this time: the server is busy" in capsys.readouterr().out
    the_map.cards = []
    run(career_ops)
    assert the_map.calls[-1][2] == {"scans": 1}, "the failed scan must not move the start on"


@pytest.mark.parametrize("broken,said", [
    (lambda root: (root / "lib/career-ops-index.mjs").unlink(), "older than the Map"),
    (lambda root: (root / "scan.mjs").unlink(), "not at"),
])
def test_a_career_ops_without_the_map(career_ops, the_map, capsys, broken, said):
    broken(career_ops)
    assert run(career_ops) == []
    assert said in capsys.readouterr().out


def test_a_state_file_it_cannot_read_is_a_fresh_start(career_ops, the_map):
    (career_ops / cmap.STATE).parent.mkdir(parents=True)
    (career_ops / cmap.STATE).write_text('{"pool": [1], "index": ', encoding="utf-8")
    the_map.cards = [card(1)]
    assert run(career_ops) == [1]


# ── What is asked ────────────────────────────────────────────────────────────

def test_titles_leaves_out_what_a_shorter_one_finds():
    cfg = {"filter": {"target_titles": ["Patient Access Representative", "patient access", "Patient  Access",
                                        "RN", "registered nurse", "internal auditor", "intern"]}}
    assert cmap.titles(cfg, []) == ["patient access", "RN", "registered nurse", "internal auditor", "intern"]
    assert cmap.titles({}, [DALLAS, REMOTE]) == ["patient access rep"]


def test_one_scan_per_country_and_easy_apply_is_not_one(career_ops, the_map, capsys):
    toronto = {"name": "Toronto", "location": "Toronto, ON", "country_indeed": "Canada", "search_terms": ["x"]}
    world = {"name": "Anywhere", "location": "", "country_indeed": "worldwide", "search_terms": ["x"]}
    run(career_ops, [DALLAS, REMOTE, toronto, world, {**DALLAS, "country_indeed": "UK", "easy_apply": True}])
    assert [code for _, code, _ in the_map.calls] == ["US", "CA"]
    assert "'Anywhere' names no single country" in capsys.readouterr().out
    assert run(career_ops, [{**DALLAS, "easy_apply": True}]) == []
    assert len(the_map.calls) == 2


def test_career_ops_gets_no_key_and_none_of_the_persons_settings(monkeypatch, tmp_path):
    for name in ("GEMINI_API_KEY", "GH_TOKEN", "CAREER_OPS_PROFILE", "CAREER_OPS_PATH"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("CAREER_OPS_TRUST_PROXY_EGRESS", "1")
    env = cmap._env(tmp_path)
    assert {k: v for k, v in env.items() if k.startswith("CAREER_OPS_")} == {
        "CAREER_OPS_TRUST_PROXY_EGRESS": "1", "CAREER_OPS_ROOT": str(tmp_path)}
    assert "GEMINI_API_KEY" not in env and "GH_TOKEN" not in env


# ── Through the stages ───────────────────────────────────────────────────────

def config(tmp_path, on=True, sites="[linkedin]"):
    path = tmp_path / "search.yml"
    path.write_text(f"""
searches:
  - {{name: "Dallas, TX", search_terms: [patient access], sites: {sites}, location: "Dallas, TX",
     country_indeed: USA, hours_old: 24, distance: 50}}
filter: {{target_titles: [patient access]}}
screen: {{liveness: true}}
career_ops_map: {{enabled: {str(on).lower()}}}
""", encoding="utf-8")
    return path


@pytest.fixture
def board(monkeypatch, tmp_path):
    out = tmp_path / "jobs.csv"
    monkeypatch.setattr(scrape, "OUTPUT_PATH", out)
    fake = SimpleNamespace(out=out, rows=[])
    monkeypatch.setattr(scrape, "scrape_jobs", lambda **kw: pd.DataFrame(fake.rows))
    return fake


@pytest.fixture
def map_today(monkeypatch):
    real = cmap.search
    monkeypatch.setattr(cmap, "search", lambda *a, **kw: real(*a, **{"today": TODAY, **kw}))


def test_scrape_adds_the_maps_jobs_after_the_boards(tmp_path, career_ops, the_map, board, map_today):
    board.rows = [{"site": "linkedin", "job_url": card(1)["url"], "title": "Patient Access Rep",
                   "company": "Trinity Health", "location": "Dallas, TX", "is_remote": False}]
    the_map.cards = [card(1), card(2, "Parkland")]
    scrape.run(config(tmp_path), career_ops_path=career_ops)
    assert [(r["site"], r["job_url"][-1]) for r in read_rows(board.out)] == [
        ("linkedin", "1"), ("career_ops_map", "2")]


@pytest.mark.parametrize("sites", ["[linkedin]", "[]"])
def test_the_map_still_counts_when_the_boards_return_nothing(tmp_path, career_ops, the_map, board, map_today, sites):
    the_map.cards = [card(2)]
    scrape.run(config(tmp_path, sites=sites), career_ops_path=career_ops)
    assert [r["job_url"][-1] for r in read_rows(board.out)] == ["2"]


def test_scrape_does_not_ask_when_it_is_off(tmp_path, career_ops, the_map, board):
    scrape.run(config(tmp_path, on=False), career_ops_path=career_ops)
    assert the_map.calls == [] and read_rows(board.out) == []


def test_screen_reads_the_description_and_records_only_a_closed_job(tmp_path, career_ops, monkeypatch):
    filtered = tmp_path / "filtered.csv"
    monkeypatch.setattr(screen, "FILTERED_PATH", filtered)
    write_rows(filtered, [{"site": cmap.SITE, "job_url": card(n)["url"], "title": "Patient Access Rep",
                           "company": f"Employer {n}", "location": "Plano, TX", "description": ""} for n in (1, 2, 3)])
    answers = {"1": (0, "Greets patients. " * 60), "2": (3, "CLOSED_POSTING HTTP 404"), "3": (1, "")}

    def node(cmd, **kw):
        assert cmd[:2] == ["node", "fetch-jd.mjs"] and cmd[3] == "--visible"
        code, out = answers[cmd[2][-1]]
        return subprocess.CompletedProcess(cmd, code, out, "")
    monkeypatch.setattr(cmap.subprocess, "run", node)
    monkeypatch.setattr(screen, "fetch_and_classify", lambda *a, **k: pytest.fail("not a board's page"))
    screen.run(config(tmp_path), career_ops_path=career_ops)
    (kept,) = read_rows(filtered)
    assert kept["job_url"][-1] == "1" and kept["description"].startswith("Greets patients.")
    history = (career_ops / "data" / "scan-history.tsv").read_text(encoding="utf-8")
    assert "HTTP" not in history and card(2)["url"] in history and "screened-dead" in history
    assert card(3)["url"] not in history, "one it could not read comes back next run"


@pytest.mark.parametrize("link, read_at", [
    ("https://acme.isolvedhire.com/jobs/1854972", "https://acme.isolvedhire.com/jobs/1854972.html"),
    ("https://acme.applicantpro.com/jobs/4315677/", "https://acme.applicantpro.com/jobs/4315677.html"),
    ("https://acme.isolvedhire.com/jobs/1854972.html", "https://acme.isolvedhire.com/jobs/1854972.html"),
    ("https://acme.isolvedhire.com/jobs/", "https://acme.isolvedhire.com/jobs/"),
    ("https://jobs.lever.co/acme/123", "https://jobs.lever.co/acme/123"),
    ("https://acme.isolvedhire.com.example.com/jobs/1", "https://acme.isolvedhire.com.example.com/jobs/1"),
])
def test_an_isolved_job_is_read_at_the_address_its_page_gives(link, read_at, tmp_path, monkeypatch):
    asked = []

    def node(cmd, **kwargs):
        asked.append(cmd[2])
        return subprocess.CompletedProcess(cmd, 0, "Greets patients and verifies insurance. " * 20, "")
    monkeypatch.setattr(cmap.subprocess, "run", node)
    job = {"job_url": link}
    [(_, result, _, _)] = cmap.classify_each([job], tmp_path)
    assert (asked, result, job["job_url"]) == ([read_at], "active", link)


def test_bridge_never_queues_a_map_job_with_no_description(tmp_path, career_ops, monkeypatch, capsys):
    """A --skip-screen run, or liveness off: a blind score reads like a real one."""
    filtered = tmp_path / "filtered.csv"
    monkeypatch.setattr(bridge, "FILTERED_PATH", filtered)
    row = {"site": cmap.SITE, "job_url": card(1)["url"], "title": "Patient Access Rep", "company": "A", "description": ""}
    write_rows(filtered, [row, {**row, "job_url": card(2)["url"], "company": "B", "description": "Greets patients."}])
    assert [o["company"] for o in bridge.run(career_ops)] == ["B"]
    assert "left out 1 career-ops Map job(s)" in capsys.readouterr().out
