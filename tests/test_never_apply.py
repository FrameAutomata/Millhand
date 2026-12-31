"""pipeline/never_apply.py: an employer the person never applies to is dropped
before scoring, and a role of theirs already on the tracker is shown and never
picked, prepared or handed over."""

import csv
import json

import pytest

from pipeline import filter as filter_mod
from pipeline import applications, handoff, never_apply, role_select
from pipeline.app import data

HEAD = ("| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n")


def tracker(tmp_path, *companies):
    co = tmp_path / "career-ops"
    (co / "data").mkdir(parents=True)
    (co / "data" / "applications.md").write_text(HEAD + "".join(
        f"| {n} | 2026-06-01 | {c} | Dev {n} | 4.{9 - n}/5 | Evaluated | x | [00{n}](reports/00{n}.md) "
        f"| https://www.linkedin.com/jobs/view/{n} — fit |\n"
        for n, c in enumerate(companies, 1)), encoding="utf-8")
    return co


@pytest.fixture
def barred(monkeypatch):
    monkeypatch.setattr(never_apply, "listed", lambda *a, **k: ("Example Bank",))


class TestMatches:
    @pytest.mark.parametrize("company", [
        "Example Bank", "example bank", "Example Bank, N.A.", "Example Bank & Company",
        "The Example Bank", "EXAMPLE  BANK", "Ｅｘａｍｐｌｅ Bank"])
    def test_the_employer_however_it_is_written(self, company):
        assert never_apply.matches(company, ["Example Bank"])

    @pytest.mark.parametrize("company", [
        "Example Banking Tools", "Example", "Bank of Example", "Counterexample Bank", "", None, "—"])
    def test_and_nobody_else(self, company):
        assert not never_apply.matches(company, ["Example Bank"])

    def test_entities_apostrophes_and_ampersands(self):
        assert never_apply.matches("Smith &amp; Sons", ["Smith and Sons"])
        assert never_apply.matches("Lowe's Companies", ["Lowes"])
        assert never_apply.matches("テスト株式会社", ["テスト"])

    @pytest.mark.parametrize("listed,company,barred", [
        ("Globex, Inc.", "Globex", True), ("Acme Corporation", "Acme", True), ("Acme Corporation", "Acme Corp.", True),
        ("Acme L.L.C.", "Acme", True), ("Acme Corporation", "Acme Robotics", False), ("Acme Solutions", "Acme", False),
        ("Globex and Company", "Globex", True), ("Globex & Co.", "Globex and Company", True), ("Globex and Sons", "Globex", False),
        ("Inc.", "Co.", False)])
    def test_a_name_with_its_inc_covers_the_employer_without(self, listed, company, barred):
        assert never_apply.matches(company, [listed]) is barred

    def test_an_empty_name_bars_nobody(self):
        assert not never_apply.matches("Acme", ["", "—"])


class TestListed:
    def _write(self, root, name, text):
        (root / "config").mkdir(exist_ok=True)
        (root / "config" / name).write_text(text, encoding="utf-8")

    def test_a_local_override_without_the_list_does_not_switch_it_off(self, tmp_path):
        self._write(tmp_path, "search.yml", "filter:\n  never_apply: [Example Bank]\n")
        self._write(tmp_path, "search.local.yml", "filter:\n  min_score: 3\n")
        assert never_apply.listed(root=tmp_path) == ("Example Bank",)

    def test_both_lists_count(self, tmp_path):
        self._write(tmp_path, "search.yml", "filter:\n  never_apply: [Example Bank]\n")
        self._write(tmp_path, "search.local.yml", "filter:\n  never_apply: [Other Co]\n")
        assert set(never_apply.listed(root=tmp_path)) == {"Example Bank", "Other Co"}
        assert set(never_apply.listed({"filter": {"never_apply": ["Third"]}}, tmp_path)) == {
            "Example Bank", "Other Co", "Third"}

    def test_the_names_on_autos_panel_count_whether_or_not_it_is_on(self, tmp_path, monkeypatch, capsys):
        """For a browser agent, a kit and the board too, not only for the form filler."""
        monkeypatch.setattr(never_apply, "_warned", set())
        applications.set_auto({"never": ["Example Bank"]})
        assert never_apply.listed(root=tmp_path) == never_apply.listed({}, tmp_path) == ("Example Bank",)
        (applications.DIR / applications.AUTO).write_text("{", encoding="utf-8")
        assert never_apply.listed(root=tmp_path) == never_apply.listed(root=tmp_path) == ()
        assert capsys.readouterr().out.count("the names listed there are NOT in effect") == 1

    def test_no_config_is_no_list(self, tmp_path):
        assert never_apply.listed(root=tmp_path) == ()

    def test_one_name_without_the_dash_counts(self):
        assert never_apply.names_in({"filter": {"never_apply": "Example Bank"}}) == ["Example Bank"]

    def test_a_list_that_cannot_be_read_is_said(self, capsys):
        assert never_apply.names_in({"filter": {"never_apply": {"Example Bank": None}}}) == []
        out = capsys.readouterr().out
        assert "NOT in effect" in out and "Example Bank" not in out


class TestBeforeScoring:
    def test_the_filter_drops_the_row_and_names_nobody(self, tmp_path, monkeypatch, capsys):
        jobs, out = tmp_path / "output" / "jobs.csv", tmp_path / "output" / "filtered_jobs.csv"
        jobs.parent.mkdir()
        with jobs.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, ["job_url", "title", "company", "location", "description",
                                   "date_posted", "is_remote", "site"])
            w.writeheader()
            for n, company in enumerate(["Example Bank, N.A.", "Acme"]):
                w.writerow({"job_url": f"https://x.example/{n}", "title": "Software Engineer",
                            "company": company, "location": "Dallas, TX", "description": "python",
                            "site": "indeed"})
        resume = tmp_path / "resume.md"
        resume.write_text("# Pat Doe\n\n## Skills\n\nPython, SQL\n", encoding="utf-8")
        monkeypatch.setattr(filter_mod, "JOBS_PATH", jobs)
        monkeypatch.setattr(filter_mod, "OUTPUT_PATH", out)
        monkeypatch.setattr(filter_mod, "KEYWORDS_PATH", tmp_path / "k.json", raising=False)
        monkeypatch.setenv("RESUME_PATH", str(resume))
        cfg = tmp_path / "search.yml"
        cfg.write_text("filter:\n  target_titles: [software engineer]\n  min_score: 1\n"
                       "  never_apply: [Example Bank]\n", encoding="utf-8")
        filter_mod.run(cfg)
        assert [r["company"] for r in csv.DictReader(out.open(encoding="utf-8"))] == ["Acme"]
        log = capsys.readouterr().out
        assert "left out 1 row(s) at employers you never apply to" in log
        assert "Example Bank" not in log


class TestARoleAlreadyOnTheTracker:
    def test_the_row_stays_and_says_so(self, tmp_path, barred):
        co = tracker(tmp_path, "Example Bank", "Acme")
        rows = data.parse_applications(co / "data" / "applications.md")
        assert [(r["company"], r["never_apply"]) for r in rows] == [("Example Bank", True), ("Acme", False)]

    def test_the_pure_text_parser_reads_no_config(self, barred):
        row = "| 1 | 2026-06-01 | Example Bank | Dev | 4/5 | Evaluated | x | [1](r.md) | n |\n"
        assert data.parse_applications_text(HEAD + row)[0]["never_apply"] is False

    def test_it_is_not_picked_for_work_that_costs_money(self, tmp_path, barred):
        co = tracker(tmp_path, "Example Bank", "Acme")
        assert [j.company for j in role_select.select(co, min_score=0)] == ["Acme"]

    def test_it_is_in_no_work_order_even_with_its_form_filled(self, tmp_path, barred, capsys):
        co, out = tracker(tmp_path, "Example Bank", "Acme"), tmp_path / "handoff"
        out.mkdir()
        (out / "role-status.jsonl").write_text(json.dumps({
            "key": handoff.role_key("Example Bank", "Dev 1"), "company": "Example Bank", "role": "Dev 1",
            "status": handoff.READY_STATUS, "keyed": handoff.IDENTITY_RULE}) + "\n", encoding="utf-8")
        assert handoff.run(queue_path=tmp_path / "none.jsonl", out_dir=out, career_ops=co) == 0
        rows = handoff.work_order_paths(out, "linkedin")[0].read_text(encoding="utf-8").splitlines()
        assert [json.loads(r)["company"] for r in rows if r.strip()] == ["Acme"]
        assert "left out 1 role(s) at employers you never apply to" in capsys.readouterr().out

    def test_a_scored_export_obeys_it_too(self, tmp_path, barred):
        queue = tmp_path / "queue.jsonl"
        queue.write_text("".join(json.dumps({
            "num": n, "company": c, "role": "Dev", "score": 4.5, "status": "Evaluated",
            "url": f"https://www.linkedin.com/jobs/view/{n}"}) + "\n"
            for n, c in enumerate(["Example Bank", "Acme"], 1)), encoding="utf-8")
        out = tmp_path / "handoff"
        assert handoff.run(queue_path=queue, out_dir=out, career_ops=tracker(tmp_path)) == 0
        assert "Example Bank" not in handoff.work_order_paths(out, "linkedin")[0].read_text(encoding="utf-8")

    def test_the_digest_neither_lists_nor_counts_it(self):
        from pipeline import daily_digest
        row = {"report_num": "1", "score_value": 4.8, "status_canonical": "Evaluated", "company": "Example Bank",
               "role": "Dev", "notes": "", "skip_decided": False, "never_apply": True}
        shown, dropped = daily_digest.select_items([row], {1: "r.md"}, ".", min_score=4.0, limit=10)
        assert (shown, dropped) == ([], [])
        assert daily_digest.select_items([{**row, "never_apply": False}], {1: "r.md"}, ".",
                                         min_score=4.0, limit=10)[0]

    def test_the_board_prepares_and_hands_over_nothing(self, tmp_path, barred, monkeypatch):
        from fastapi.testclient import TestClient

        from pipeline.app import server
        co = tracker(tmp_path, "Example Bank")
        monkeypatch.setattr(server, "_career_ops_local", lambda: co)
        monkeypatch.setattr(server, "_career_ops", lambda: co, raising=False)
        row = data.parse_applications(co / "data" / "applications.md")[0]
        monkeypatch.setattr(server, "_resolve_row", lambda *a, **k: row)
        monkeypatch.setattr(server, "_find_role", lambda num: row)
        client = TestClient(server.app, base_url="http://localhost:8765")
        kit = client.post("/api/kit/build", json={"num": "1", "company": "Example Bank", "role": "Dev 1",
                                                  "url": row["posting_url"], "req": ""})
        prompt = client.get("/api/handoff/role-prompt/1")
        for answer in (kit, prompt):
            assert answer.status_code == 409
            assert "Example Bank is on your never-apply list" in answer.json()["detail"]
