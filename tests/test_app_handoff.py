"""UI handoff endpoints: build the browser-agent work-order from the triage UI
(batch — the old "Batch apply" slot) and produce a paste-ready, agent-agnostic
prompt for handing off ONE specific role from the report pane.

The UI never launches a browser agent (none of them expose a programmatic
session API) — it produces the artifacts + prompts the user pastes into
whichever agent they use. Skips if FastAPI isn't installed."""

import importlib
import json
import sys
import threading
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from pipeline import handoff, kit_files  # noqa: E402


TRACKER = (
    "# Applications Tracker\n\n"
    "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
    "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
    "| 1 | 2026-07-01 | Acme | AI Engineer | 4.8/5 | Evaluated | X | [001](reports/001-acme.md) | https://www.linkedin.com/jobs/view/101 — strong fit |\n"
    "| 2 | 2026-07-01 | Globex | Backend Engineer | 4.2/5 | Evaluated | X | [002](reports/002-globex.md) | no url recorded here |\n"
)


@pytest.fixture
def client(tmp_path, monkeypatch):
    career_ops = tmp_path / "career-ops"
    (career_ops / "data").mkdir(parents=True)
    (career_ops / "reports").mkdir()
    (career_ops / "config").mkdir()
    (career_ops / "data" / "applications.md").write_text(TRACKER, encoding="utf-8")
    (career_ops / "reports" / "001-acme.md").write_text("# Acme — AI Engineer\nStrong fit.", encoding="utf-8")
    (career_ops / "config" / "profile.yml").write_text('candidate:\n  full_name: "Jane Dev"\n', encoding="utf-8")
    monkeypatch.setenv("CAREER_OPS_PATH", str(career_ops))
    # The UI writes the work-order where the user's agent can reach it.
    monkeypatch.setenv("HANDOFF_OUT_DIR", str(tmp_path / "agent-home"))

    from pipeline.app import server
    importlib.reload(server)
    return TestClient(server.app, base_url="http://localhost")


def _fake_run(out_dir, rows=0, board="linkedin", ready=0):
    """A handoff.run stand-in that writes ONE site's work-order with `rows`
    fresh entries plus `ready` re-emitted ready-to-submit ones (the real run
    writes next-roles-<site>.{jsonl,md} per site)."""
    def run(**kw):
        run.captured = kw
        out_dir.mkdir(parents=True, exist_ok=True)
        jsonl, md = handoff.work_order_paths(out_dir, board)
        lines = [json.dumps({"rank": i + 1, "company": "Acme", "role": "AI Engineer",
                             "board": board, "url": "u", "status": ""}) for i in range(rows)]
        lines += [json.dumps({"rank": rows + i + 1, "company": f"Ready{i}", "role": "Dev",
                              "board": board, "url": "u", "status": handoff.READY_STATUS,
                              "resume_from": handoff.READY_STATUS}) for i in range(ready)]
        jsonl.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        md.write_text("# Work order\n", encoding="utf-8")
        return 0
    return run


def _fake_run_with_log(out_dir, rows=1, board="linkedin",
                       lines=("[handoff] scanning queue", "[handoff] wrote work-order")):
    """A handoff.run stand-in that PRINTS progress lines (like the real run)
    before writing its work-order — so a test can assert those lines are
    captured and surfaced for the UI to stream."""
    base = _fake_run(out_dir, rows=rows, board=board)
    def run(**kw):
        for ln in lines:
            print(ln)
        return base(**kw)
    return run


def _wait_done(client, job_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/api/handoff/build-status/{job_id}").json()
        if body["status"] in ("done", "failed"):
            return body
        time.sleep(0.02)
    raise AssertionError("build task never finished")


# ── Batch: POST /api/handoff/build ─────────────────────────────────────────────
class TestBuildEndpoint:
    def test_build_passes_options_through_and_reports_counts(self, client, tmp_path, monkeypatch):
        fake_run = _fake_run(tmp_path / "agent-home", rows=1)
        monkeypatch.setattr("pipeline.handoff.run", fake_run)
        r = client.post("/api/handoff/build",
                        json={"board": "linkedin", "limit": 25, "tailor": True})
        assert r.status_code == 200
        body = _wait_done(client, r.json()["job_id"])
        assert body["status"] == "done"
        # Options reached handoff.run unchanged.
        assert fake_run.captured["board"] == "linkedin"
        assert fake_run.captured["limit"] == 25
        assert fake_run.captured["tailor"] is True
        # L2: the UI passes its ROOT-anchored career-ops so a relative
        # CAREER_OPS_PATH resolves the same as everywhere else in the server.
        assert fake_run.captured["career_ops"] is not None
        assert str(fake_run.captured["career_ops"]).endswith("career-ops")
        # Result reports one session per site — here a single LinkedIn session.
        result = body["result"]
        assert result["total_fresh"] == 1
        assert result["total_ready"] == 0
        assert len(result["sessions"]) == 1
        s = result["sessions"][0]
        assert s["board"] == "linkedin"
        assert s["fresh"] == 1
        assert s["ready"] == 0
        assert s["work_order"].endswith("next-roles-linkedin.jsonl")
        assert "agent-home" in s["work_order"]   # HANDOFF_OUT_DIR honored

    def test_ready_rows_counted_apart_from_fresh(self, client, tmp_path, monkeypatch):
        # A re-emitted ready-to-submit row (a form waiting on the person's click)
        # is reported as `ready`, never inflating `fresh` — the UI shows the two
        # as different asks.
        monkeypatch.setattr("pipeline.handoff.run",
                            _fake_run(tmp_path / "agent-home", rows=1, ready=2))
        body = _wait_done(client, client.post("/api/handoff/build", json={}).json()["job_id"])
        result = body["result"]
        assert result["total_fresh"] == 1 and result["total_ready"] == 2
        assert result["sessions"][0]["fresh"] == 1 and result["sessions"][0]["ready"] == 2

    def test_result_includes_agent_agnostic_kickoff_prompt(self, client, tmp_path, monkeypatch):
        fake_run = _fake_run(tmp_path / "agent-home", rows=1)
        monkeypatch.setattr("pipeline.handoff.run", fake_run)
        r = client.post("/api/handoff/build", json={})
        body = _wait_done(client, r.json()["job_id"])
        sessions = body["result"]["sessions"]
        assert len(sessions) == 1
        kickoff = sessions[0]["kickoff"]
        # Paste-ready per site: names that site's work-order file and the
        # writeback statuses, and never hard-codes a specific browser agent.
        assert "next-roles-linkedin.jsonl" in kickoff
        assert "applied" in kickoff and "skip:" in kickoff
        assert "cowork" not in kickoff.lower()

    def test_empty_build_reports_no_sessions(self, client, tmp_path, monkeypatch):
        # A build that finds nothing fresh (0 rows written) reports zero sessions
        # rather than a phantom empty one.
        monkeypatch.setattr("pipeline.handoff.run", _fake_run(tmp_path / "agent-home", rows=0))
        r = client.post("/api/handoff/build", json={})
        body = _wait_done(client, r.json()["job_id"])
        assert body["status"] == "done"
        assert body["result"]["sessions"] == []
        assert body["result"]["total_fresh"] == 0

    def test_build_single_flight_409(self, client, monkeypatch):
        release = threading.Event()

        def slow_run(**kw):
            release.wait(timeout=5)
            return 0

        monkeypatch.setattr("pipeline.handoff.run", slow_run)
        first = client.post("/api/handoff/build", json={})
        assert first.status_code == 200
        try:
            second = client.post("/api/handoff/build", json={})
            assert second.status_code == 409
        finally:
            release.set()
        _wait_done(client, first.json()["job_id"])

    def test_build_rejects_unknown_board(self, client, monkeypatch):
        # `board` is unconstrained on the wire; an unknown one is rejected before
        # a build spins up (else run() writes a stray next-roles-<garbage>.jsonl).
        called = []
        monkeypatch.setattr("pipeline.handoff.run", lambda **kw: called.append(kw) or 0)
        r = client.post("/api/handoff/build", json={"board": "linkdin"})
        assert r.status_code == 400
        assert not called            # never reached handoff.run

    def test_build_refused_during_local_pipeline_run(self, client, monkeypatch):
        from pipeline.app import server
        monkeypatch.setattr(server.local_run, "is_running", lambda: True)
        r = client.post("/api/handoff/build", json={})
        assert r.status_code == 409

    def test_build_failure_surfaces_as_failed_task(self, client, monkeypatch):
        monkeypatch.setattr("pipeline.handoff.run", lambda **kw: 1)
        r = client.post("/api/handoff/build", json={})
        body = _wait_done(client, r.json()["job_id"])
        assert body["status"] == "failed"

    def test_unknown_task_404(self, client):
        assert client.get("/api/handoff/build-status/nope").status_code == 404


# ── Build log streaming: build-status exposes the captured build log ───────────
# Parity with the local pipeline run, which streams its log to the UI. The
# work-order build prints [handoff] progress; the status endpoint surfaces a
# tail of it so the 🤝 panel can show what's happening (esp. during a
# minutes-long --tailor build) instead of a bare spinner.
class TestBuildLogStream:
    def test_status_surfaces_captured_build_log_when_done(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr("pipeline.handoff.run",
                            _fake_run_with_log(tmp_path / "agent-home", rows=1))
        r = client.post("/api/handoff/build", json={})
        body = _wait_done(client, r.json()["job_id"])
        assert body["status"] == "done"
        assert "log_tail" in body
        assert "[handoff] scanning queue" in body["log_tail"]
        assert "[handoff] wrote work-order" in body["log_tail"]

    def test_running_build_streams_partial_log(self, client, tmp_path, monkeypatch):
        # The log must be visible WHILE running — not only after completion —
        # so a long tailor build shows live progress.
        release = threading.Event()

        def slow_run(**kw):
            print("[handoff] started, tailoring")
            sys.stdout.flush()
            release.wait(timeout=5)
            return 0

        monkeypatch.setattr("pipeline.handoff.run", slow_run)
        job_id = client.post("/api/handoff/build", json={}).json()["job_id"]
        try:
            deadline = time.time() + 3
            seen = ""
            while time.time() < deadline:
                b = client.get(f"/api/handoff/build-status/{job_id}").json()
                seen = b.get("log_tail", "")
                if b["status"] == "running" and "started, tailoring" in seen:
                    break
                time.sleep(0.02)
            assert "started, tailoring" in seen
        finally:
            release.set()
        _wait_done(client, job_id)

    def test_new_build_does_not_show_previous_builds_log(self, client, tmp_path, monkeypatch):
        # A fresh build must not briefly surface the PRIOR build's log: the build
        # endpoint clears the log (under the lock the status poll also takes)
        # before publishing the task, so a poll can't win the race and read stale
        # content before the worker thread truncates the file.
        monkeypatch.setattr("pipeline.handoff.run",
                            _fake_run_with_log(tmp_path / "agent-home", rows=1,
                                               lines=("[handoff] AAA-from-build-A",)))
        first = _wait_done(client, client.post("/api/handoff/build", json={}).json()["job_id"])
        assert "AAA-from-build-A" in first["log_tail"]

        # Build B blocks before printing anything; its first status read must be
        # clean, not build A's tail.
        release = threading.Event()

        def slow_run(**kw):
            release.wait(timeout=5)
            return 0

        monkeypatch.setattr("pipeline.handoff.run", slow_run)
        job_b = client.post("/api/handoff/build", json={}).json()["job_id"]
        try:
            status = client.get(f"/api/handoff/build-status/{job_b}").json()
            assert status["status"] == "running"
            assert "AAA-from-build-A" not in status["log_tail"]
        finally:
            release.set()
        _wait_done(client, job_b)

    def test_build_log_redirect_is_scoped(self, client, tmp_path, monkeypatch):
        # Redirecting the build's stdout must not permanently swallow the
        # server's own stdout: whatever sys.stdout was before the build, it's
        # restored after (the redirect is scoped to the build, not global).
        before = sys.stdout
        monkeypatch.setattr("pipeline.handoff.run",
                            _fake_run_with_log(tmp_path / "agent-home", rows=1))
        _wait_done(client, client.post("/api/handoff/build", json={}).json()["job_id"])
        assert sys.stdout is before


# ── Single role: GET /api/handoff/role-prompt/{num} ────────────────────────────
class TestRolePrompt:
    def test_prompt_contains_role_facts_and_writeback(self, client):
        r = client.get("/api/handoff/role-prompt/1")
        assert r.status_code == 200
        body = r.json()
        assert body["company"] == "Acme"
        prompt = body["prompt"]
        assert "Acme" in prompt and "AI Engineer" in prompt
        assert "https://www.linkedin.com/jobs/view/101" in prompt
        assert "001-acme.md" in prompt          # evaluation report path
        assert "PROFILE.md" in prompt           # the living master (not the raw profile.yml)
        assert "profile.yml" not in prompt
        assert "next-roles-linkedin.jsonl" in prompt   # writeback target (the role's site file)
        assert "applied" in prompt and "skip:" in prompt
        assert "cowork" not in prompt.lower()   # agent-agnostic (public template)

    def test_a_blank_profile_is_replaced_before_the_agent_is_pointed_at_it(self, client, tmp_path):
        """The agent reads PROFILE.md directly, not through resolve_profile_md, so
        the per-role hand-off replaces a blank one setup left (#283), as a
        handoff build's bootstrap does."""
        home = tmp_path / "agent-home"
        home.mkdir()
        (home / handoff.HANDOFF_PROFILE).write_text(handoff.render_profile_md(), encoding="utf-8")
        assert client.get("/api/handoff/role-prompt/1").status_code == 200
        profile = (home / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8")
        assert "Jane Dev" in profile

    def test_a_lan_peer_changes_no_files(self, client, tmp_path, monkeypatch):
        """This is a GET, and from the LAN the UI changes nothing but the board
        (_LAN_MUTABLE): only the person at the machine gets the files updated."""
        from types import SimpleNamespace
        from pipeline.app import server
        home = tmp_path / "agent-home"
        home.mkdir()
        (home / handoff.HANDOFF_PROFILE).write_text(handoff.render_profile_md(), encoding="utf-8")
        monkeypatch.setattr(server, "_lan_enabled", lambda: True)
        monkeypatch.setattr(server, "_peer_is_local_admin", lambda request: False)
        server.handoff_role_prompt("1", SimpleNamespace())
        assert handoff.is_unfilled_seed((home / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8"))
        assert not (home / handoff.HANDOFF_README).exists()

    def test_prompt_includes_this_postings_tailored_resume_and_letter(self, client, tmp_path):
        """From the posting's apply kit, current for this role — never a
        company file, which named whichever role there was built last."""
        import os
        from pipeline import cover_letters, kit_files, resume_content
        from pipeline.role_select import ApplyJob
        co = tmp_path / "career-ops"
        home = tmp_path / "agent-home"
        home.mkdir()
        (home / handoff.HANDOFF_PROFILE).write_text("# Jane Dev\n\nAnalyst.\n", encoding="utf-8")
        os.utime(home / handoff.HANDOFF_PROFILE, (1_000_000, 1_000_000))
        (co / "output").mkdir()
        (co / "output" / "Acme - resume.pdf").write_bytes(b"%PDF-1.4 legacy")
        job = ApplyJob(num="1", company="Acme", role="AI Engineer",
                       url="https://www.linkedin.com/jobs/view/101", score=4.8,
                       report_path="reports/001-acme.md", report_num="001")
        pdf, marker = resume_content.resume_paths(co, job)
        pdf.parent.mkdir(parents=True)
        pdf.write_bytes(b"%PDF-1.4 tailored")
        kit_files.write_marker(marker, resume_content._built_for("AI Engineer", ""))
        cover, cover_marker = cover_letters.letter_paths(co, job)
        cover.write_text("Dear Acme,", encoding="utf-8")
        kit_files.write_marker(cover_marker, cover_letters._letter_mark(co, job))
        prompt = client.get("/api/handoff/role-prompt/1").json()["prompt"]
        assert f"Tailored resume: {pdf}" in prompt
        assert f"Cover letter (use it where the form asks for one): {cover}" in prompt
        assert "Acme - resume.pdf" not in prompt

    def test_prompt_without_cache_points_at_default_resume(self, client):
        prompt = client.get("/api/handoff/role-prompt/1").json()["prompt"]
        assert "resume" in prompt.lower()
        assert "Acme - resume.pdf" not in prompt

    @pytest.mark.by_hand
    @pytest.mark.parametrize("policy", ["stop-before-submit", "submit-easy-apply", "submit-all"])
    def test_a_linkedin_role_is_the_persons_to_send(self, client, monkeypatch, policy):
        monkeypatch.setenv(handoff.SUBMIT_POLICY_ENV, policy)
        r = client.get("/api/handoff/role-prompt/1")
        assert r.status_code == 409 and r.json()["detail"].startswith(handoff.BY_HAND)
        assert "Apply kit" in handoff.BY_HAND

    @pytest.mark.by_hand
    @pytest.mark.parametrize("own, sent", [("https://careers.acme.example/7", True),
                                           ("https://job-boards.greenhouse.io/acme/jobs/7", False)])
    def test_its_employers_own_posting_goes_to_the_agent_instead(self, client, tmp_path, own, sent):
        """Once a kit or a work-order build has found it; the hand-off asks nobody. Not
        where the form checks for bots."""
        from pipeline import employer_posting
        from pipeline.role_select import ApplyJob
        career_ops = tmp_path / "career-ops"
        job = ApplyJob(num="1", company="Acme", role="AI Engineer",
                       url="https://www.linkedin.com/jobs/view/101", score=4.8)
        kit_files.save_jd(career_ops, job.url, job.role, "Build the tools our support team uses.")
        employer_posting._save(career_ops, job, employer_posting.Posting(
            employer_posting.CONFIRMED, url=own, checked="2026-12-01T00:00:00+00:00"))
        r = client.get("/api/handoff/role-prompt/1")
        assert r.status_code == (200 if sent else 409)
        if not sent:
            return
        prompt = r.json()["prompt"]
        assert "Posting: https://careers.acme.example/7" in prompt
        assert "linkedin.com" not in prompt and '"found_as": "linkedin:101"' in prompt
        # Not once that posting has a card of its own, whatever happened to it.
        tracker = career_ops / "data" / "applications.md"
        tracker.write_text(tracker.read_text(encoding="utf-8") + (
            f"| 3 | 2026-07-02 | Acme Widgets | AI Engineer | 4.5/5 | Applied | X | [003](reports/003-acme.md) | {own} |\n"),
            encoding="utf-8")
        r = client.get("/api/handoff/role-prompt/1")
        assert r.status_code == 409 and "Acme Widgets - AI Engineer" in r.json()["detail"]

    @pytest.mark.by_hand
    @pytest.mark.parametrize("how", ["by hand", "by an agent"])
    @pytest.mark.parametrize("link", ["https://careers.acme.example/7", "https://www.indeed.com/viewjob?jk=0123456789abcdef"])
    @pytest.mark.parametrize("company", ["Acme", "Acme Widgets"])
    def test_a_posting_already_applied_to_is_not_given_for_another_card(self, client, tmp_path, how, link, company):
        """Found on LinkedIn, sent at the employer's site, and found again elsewhere."""
        from pipeline import employer_posting
        from pipeline.role_select import ApplyJob
        career_ops, own = tmp_path / "career-ops", "https://careers.acme.example/7"
        first = ApplyJob("1", "Acme", "AI Engineer", "https://www.linkedin.com/jobs/view/101", 4.8)
        second = ApplyJob("3", company, "AI Engineer", link, 4.5)
        for job in (first, second):
            kit_files.save_jd(career_ops, job.url, job.role, "Build the tools our support team uses.")
            if how == "by hand" or job is second:
                employer_posting._save(career_ops, job, employer_posting.Posting(
                    employer_posting.CONFIRMED, url=own, checked="2026-12-01T00:00:00+00:00"))
        tracker = career_ops / "data" / "applications.md"
        text = tracker.read_text(encoding="utf-8") + (
            f"| 3 | 2026-07-02 | {company} | AI Engineer | 4.5/5 | Evaluated | X | [003](reports/003-acme.md) | {link} |\n")
        if how == "by hand":
            text = text.replace("4.8/5 | Evaluated", "4.8/5 | Applied")
        else:
            handoff.write_tracker(tmp_path / "agent-home" / handoff.DEFAULT_TRACKER_NAME, [handoff.TrackedRole(
                key=handoff.role_key("Acme", "AI Engineer"), company="Acme", role="AI Engineer", status="applied",
                url=first.url, employer_url=own, source="writeback")])
        tracker.write_text(text, encoding="utf-8")
        r = client.get("/api/handoff/role-prompt/3")
        assert r.status_code == 409 and "Acme - AI Engineer" in r.json()["detail"]

    @pytest.mark.by_hand
    def test_a_role_on_a_form_that_checks_for_bots_is_the_persons(self, client, tmp_path):
        tracker = tmp_path / "career-ops" / "data" / "applications.md"
        tracker.write_text(tracker.read_text(encoding="utf-8").replace(
            "https://www.linkedin.com/jobs/view/101", "https://jobs.lever.co/acme/101"), encoding="utf-8")
        r = client.get("/api/handoff/role-prompt/1")
        assert r.status_code == 409 and "Lever" in r.json()["detail"] and "Apply kit" in r.json()["detail"]
        assert "employer's own posting" not in r.json()["detail"]

    def test_unknown_num_404(self, client):
        assert client.get("/api/handoff/role-prompt/999").status_code == 404

    def test_row_without_url_400(self, client):
        r = client.get("/api/handoff/role-prompt/2")
        assert r.status_code == 400
        assert "url" in r.json()["detail"].lower()
