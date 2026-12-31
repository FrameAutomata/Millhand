"""Route smoke tests for pipeline/app/server.py.

Skips entirely if FastAPI isn't installed (it's an optional UI dependency in
requirements-ui.txt, not part of the core pipeline deps)."""

import importlib
import json
import os
import re
import shutil
import threading
from html.parser import HTMLParser
from pathlib import Path

import pytest

from pipeline import agent_cli, state_sync
# Taken before any test stands one in: the Add-Job owner tests replace
# net_guard.check_url, and one of them wants the real check back.
from pipeline.net_guard import check_url as REAL_CHECK_URL
# And before conftest refuses every real gh call: the no-gh tests want the
# real refusal of a gh that is not there.
from pipeline.app.gh import _run as REAL_GH_RUN
from tests.test_agent_cli import _which

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
from tests.conftest import nameless

from tests.test_app_onboard import RETIRED_FORM_VALUES, _node_workdir, needs_npm_packages  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Point the server at a tmp career-ops dir with one tracker row + report,
    then return a TestClient bound to a freshly-imported app."""
    career_ops = tmp_path / "career-ops"
    (career_ops / "data").mkdir(parents=True)
    (career_ops / "reports").mkdir(parents=True)
    (career_ops / "data" / "applications.md").write_text(
        "# Applications Tracker\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 1 | 2026-05-27 | Acme | Eng | 4.2/5 | Evaluated | ❌ | [001](reports/001-acme.md) | APPLY |\n",
        encoding="utf-8",
    )
    (career_ops / "reports" / "001-acme.md").write_text(
        "# Acme — Eng\n\n**Score:** 4.2/5\n\nGreat match.", encoding="utf-8"
    )
    monkeypatch.setenv("CAREER_OPS_PATH", str(career_ops))

    # Re-import the server so its module-level paths pick up the env var. The
    # _career_ops() helper reads the env at request time, so a plain import is
    # fine, but reload keeps the test hermetic across runs.
    from pipeline.app import server
    importlib.reload(server)
    # The .ui-cache paths (status-overrides, pushed-overrides, the artifact
    # scratch dir) are isolated by autouse conftest fixtures.
    return TestClient(server.app, base_url="http://localhost")


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["applications_md_exists"] is True


def _pulled_before():
    """A cloud tracker an earlier pull left (state_sync.CLOUD_TRACKER_FILE),
    matching the local one — what an offline Push tells cloud rows from local
    ones by. Without one it sends nothing and keeps everything."""
    from pipeline.app import server
    state_sync.CLOUD_TRACKER_FILE.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(server._career_ops_local() / "data" / "applications.md",
                    state_sync.CLOUD_TRACKER_FILE)


def test_the_days_packets_are_marked_on_the_rows(client):
    """By the status the board shows: one marked Applied a moment ago is off the list."""
    from pipeline import kit_files, packets
    from pipeline.app import server
    co = server._career_ops_local()
    (co / "data" / "applications.md").write_text(KIT_TRACKER, encoding="utf-8")
    assert {r["packet"] for r in client.get("/api/jobs").json()["rows"]} == {""}
    key = kit_files.kit_key(KIT_URL, KIT_ROW["role"])
    (co / packets.PACKETS_JSON).parent.mkdir(parents=True, exist_ok=True)
    (co / packets.PACKETS_JSON).write_text(json.dumps({"ready": [key]}), encoding="utf-8")
    assert [r["num"] for r in client.get("/api/jobs").json()["rows"] if r["packet"] == "ready"] == [KIT_ROW["num"]]
    assert client.post("/api/status", json={**KIT_ROW, "status": "Applied"}).status_code == 200
    assert {r["packet"] for r in client.get("/api/jobs").json()["rows"]} == {""}


def test_list_jobs(client):
    r = client.get("/api/jobs")
    assert r.status_code == 200
    payload = r.json()
    assert payload["source"] == "applications"
    jobs = payload["rows"]
    assert len(jobs) == 1
    assert jobs[0]["company"] == "Acme"
    assert jobs[0]["score_value"] == 4.2
    assert jobs[0]["report_num"] == "001"


def test_get_report_renders(client):
    r = client.get("/api/reports/001")
    assert r.status_code == 200
    assert "Acme" in r.text
    assert "Great match" in r.text


def test_get_report_404_for_unknown(client):
    r = client.get("/api/reports/999")
    assert r.status_code == 404
    assert "not_here_yet" not in r.json()


def test_a_report_still_in_the_cloud_says_so(client):
    """On a board attached mid-history most rows link a report the cloud has
    and the board does not yet: "not found" read as lost. One no pulled cloud
    tracker links stays the plain 404 above, as on a local install."""
    state_sync.CLOUD_TRACKER_FILE.parent.mkdir(parents=True, exist_ok=True)
    state_sync.CLOUD_TRACKER_FILE.write_text(
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 7 | 2026-05-27 | Initech | QA | 4.0/5 | Evaluated | ❌ | [007](reports/007-i.md) | x |\n",
        encoding="utf-8")
    r = client.get("/api/reports/007")
    assert r.status_code == 404
    assert r.json() == {"detail": state_sync.REPORT_NOT_HERE_YET, "not_here_yet": True}
    assert "not_here_yet" not in client.get("/api/reports/999").json()


def test_the_report_pane_shows_the_not_here_yet_sentence():
    js = (Path(__file__).resolve().parent.parent / "pipeline" / "app" / "static" / "app.js"
          ).read_text(encoding="utf-8")
    pane = js[js.index("async function openReport("):js.index("function escapeHtml(")]
    assert "reportMissing(resp)" in pane and "body.not_here_yet" in pane
    assert "escapeHtml(await reportMissing(resp))" in pane     # the sentence is text, not markup
    assert '"Report not found."' in pane                       # everything else, as before


def test_jobs_carry_the_newest_evaluations_posting(client):
    """What the report pane's "Open posting" opens (#256). merge-tracker keeps
    a re-evaluated row's old Notes first, so the first URL in the cell is the
    posting that died; the #190 backfill puts the live one at the very end."""
    _add_local_only_row(2, "Beta", notes="https://b/old — APPLY. "
                        "Re-eval 2026-09-08 (4.1→4.2): https://b/new — APPLY")
    _add_local_only_row(3, "Gamma", notes="https://c/old — APPLY. "
                        "Re-eval 2026-09-08 (4.1→4.7): CONSIDER — https://c/new")
    rows = client.get("/api/jobs").json()["rows"]
    assert {r["company"]: r["posting_url"] for r in rows} == {
        "Acme": "", "Beta": "https://b/new", "Gamma": "https://c/new"}


@pytest.mark.parametrize("header, body, sent", [
    ("**URL:** https://x/j/7", "See https://y/8", "https://x/j/7"),
    ("**URL:** N/A", "Pay: https://www.levels.fyi/x", None),
    # A job description archived below the header, with the employer's own line.
    ("**Score:** 4.1/5", "URL: https://acme.example/careers", None),
    # A header is latin-1, which no Japanese path is; %20 stays as written.
    ("**URL:** https://x/求人?a=%20b&c=1#d", "", "https://x/%E6%B1%82%E4%BA%BA?a=%20b&c=1#d"),
])
def test_a_report_comes_with_the_posting_its_header_names(client, header, body, sent):
    """What "Open posting" opens for a row with no URL in its Notes. It was
    the first link anywhere in the report, a pay site's included (#256)."""
    from pipeline.app import server
    (server._career_ops_local() / "reports" / "001-acme.md").write_text(
        f"# Acme — Eng\n\n{header}\n\n---\n\n{body}\n", encoding="utf-8")
    r = client.get("/api/reports/001")
    assert r.status_code == 200 and "Acme — Eng" in r.text
    assert r.headers.get(server.POSTING_URL_HEADER) == sent


def test_index_served(client):
    # The SPA shell should be served at root.
    r = client.get("/")
    assert r.status_code == 200
    assert "Triage" in r.text


def test_run_triggers_workflow(client, mocker):
    from pipeline.app import server
    mocker.patch.object(server.gh, "_resolve_gh", return_value="/usr/bin/gh")
    trigger = mocker.patch.object(server.gh, "trigger_workflow")
    r = client.post("/api/run")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "workflow": state_sync.DAILY_WORKFLOW}
    trigger.assert_called_once_with(state_sync.DAILY_WORKFLOW)


def test_run_surfaces_gh_error(client, mocker):
    """Locally gh's own text is the answer, as it always was."""
    from pipeline.app import server
    mocker.patch.object(server.gh, "_resolve_gh", return_value="/usr/bin/gh")
    mocker.patch.object(server.gh, "trigger_workflow",
                        side_effect=server.gh.GhError("gh not authenticated"))
    r = client.post("/api/run")
    assert r.status_code == 502
    assert "not authenticated" in r.json()["detail"]


def test_refresh_404_when_no_runs(client, mocker):
    from pipeline.app import server
    mocker.patch.object(server.gh, "latest_successful_run", return_value=None)
    r = client.post("/api/refresh")
    assert r.status_code == 404


def test_refresh_downloads_and_repoints(client, tmp_path, mocker):
    from pipeline.app import server
    art = tmp_path / "dl" / "pipeline-output-7"
    (art / "data").mkdir(parents=True)
    (art / "reports").mkdir(parents=True)
    (art / "data" / "applications.md").write_text(
        "# Applications Tracker\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 9 | 2026-05-27 | Refreshed Co | Eng | 4.9/5 | Evaluated | ❌ | [009](reports/009-x.md) | APPLY |\n",
        encoding="utf-8",
    )
    # The daily's run only: 009-x.md is linked and not here, so the Refresh's
    # report backfill asks for an Export Reports run too, and a fake that
    # answers every workflow would hand it the daily's artifact as the export.
    mocker.patch.object(
        server.gh, "latest_successful_run",
        side_effect=lambda workflows, *a, **k: (
            {"databaseId": 7, "createdAt": "t", "displayTitle": "Daily"}
            if workflows == state_sync.PIPELINE_WORKFLOWS else None))
    mocker.patch.object(server.gh, "download_artifact", return_value=art)
    r = client.post("/api/refresh")
    assert r.status_code == 200
    assert r.json()["run_id"] == 7
    assert (r.json()["backfilled"], r.json()["missing_reports"]) == (0, 1)
    assert not state_sync.REPORT_EXPORT_FILE.exists()
    # Refresh merges the artifact INTO local; /api/jobs (always local) shows it.
    jobs = client.get("/api/jobs").json()
    assert any(row["company"] == "Refreshed Co" for row in jobs["rows"])


def test_set_status_records_override(client):
    r = client.post("/api/status", json={"num": "1", "status": "Applied"})
    assert r.status_code == 200
    assert r.json()["pending"] == 1
    # /api/jobs should now overlay the pending status on that row.
    jobs = client.get("/api/jobs").json()
    assert jobs["pending"] == 1
    row = jobs["rows"][0]
    assert row["status_canonical"] == "Applied"
    assert row["pending"] is True


def _add_local_only_row(num=2, company="Beta", role="Analyst", notes="x"):
    """Append a row only this board has (an Add-Job) to the client's tracker."""
    from pipeline.app import server
    apps = server._career_ops_local() / "data" / "applications.md"
    apps.write_text(apps.read_text(encoding="utf-8") +
                    f"| {num} | 2026-12-01 | {company} | {role} | 4.0/5 | Evaluated | ❌ "
                    f"| [{num:03d}](reports/{num:03d}-b.md) | {notes} |\n", encoding="utf-8")


def test_set_status_follows_the_identity_a_stale_tab_sent(client):
    """A tab opened before a Refresh holds Beta as #1; the Refresh renumbered
    Beta to #2 and gave #1 to another role. The write lands on Beta."""
    from pipeline.app import data
    _add_local_only_row()
    r = client.post("/api/status", json={"num": "1", "status": "Applied",
                                         "company": "Beta", "role": "Analyst"})
    assert r.status_code == 200
    assert data.load_status_overrides() == {
        "2": {"status": "Applied", "company": "Beta", "role": "Analyst"}}
    rows = {row["company"]: row for row in client.get("/api/jobs").json()["rows"]}
    assert rows["Beta"]["status_canonical"] == "Applied" and rows["Beta"]["pending"] is True
    assert rows["Acme"]["status_canonical"] == "Evaluated"


def test_set_status_tells_apart_two_reqs_sharing_a_title_by_the_posting(client):
    """The stale tab's number names R-100 now, which has the same company and
    role as the R-200 the person moved; the posting URL it sent decides."""
    from pipeline.app import data
    r100, r200 = "https://jobs.example/mercy/r-100", "https://jobs.example/mercy/r-200"
    _add_local_only_row(2, "Mercy", "Rep", notes=r100)
    _add_local_only_row(3, "Mercy", "Rep", notes=r200)
    r = client.post("/api/status", json={"num": "2", "status": "Applied", "company": "Mercy",
                                         "role": "Rep", "url": r200})
    assert r.status_code == 200
    assert data.load_status_overrides() == {
        "3": {"status": "Applied", "company": "Mercy", "role": "Rep", "url": r200}}
    rows = {row["posting_url"]: row["status_canonical"]
            for row in client.get("/api/jobs").json()["rows"] if row["posting_url"]}
    assert rows == {r100: "Evaluated", r200: "Applied"}


def test_set_status_refuses_a_stale_tabs_write_on_a_req_now_gone(client):
    """The tab showed R-200; a Refresh since kept only the cloud's R-100 for
    the title. Its req id is what says the one row left is another opening —
    by title alone the write landed on R-100."""
    from pipeline.app import data
    _add_local_only_row(2, "Mercy", "Rep", notes="req R-100 — https://jobs.example/mercy/r-100")
    r = client.post("/api/status", json={"num": "3", "status": "Applied", "company": "Mercy",
                                         "role": "Rep", "url": "https://jobs.example/mercy/r-200",
                                         "req": "R-200"})
    assert r.status_code == 409 and data.load_status_overrides() == {}


def test_set_status_on_a_row_that_is_gone_is_a_409(client):
    from pipeline.app import data
    r = client.post("/api/status", json={"num": "1", "status": "Applied",
                                         "company": "Initech", "role": "QA"})
    assert r.status_code == 409 and "reloaded" in r.json()["detail"]
    assert data.load_status_overrides() == {}


def test_push_saves_a_local_only_rows_status_and_says_so(client, mocker):
    from pipeline.app import data, server
    _pulled_before()                                # the cloud has Acme alone
    _add_local_only_row()
    client.post("/api/status", json={"num": "2", "status": "Applied",
                                     "company": "Beta", "role": "Analyst"})
    mocker.patch.object(server.gh, "latest_successful_run", return_value=None)
    trigger = mocker.patch.object(server.gh, "trigger_workflow")
    body = client.post("/api/push-status").json()
    assert (body["pushed"], body["saved_locally"]) == (0, 1)
    trigger.assert_not_called()
    jobs = client.get("/api/jobs").json()
    assert jobs["pending"] == 0
    beta = next(row for row in jobs["rows"] if row["company"] == "Beta")
    assert beta["status_canonical"] == "Applied" and not beta.get("pending")
    assert data.load_status_overrides() == {}


def test_the_board_sends_the_rows_identity_and_reports_local_saves():
    """The two halves of the fix the server cannot do alone: the identity a
    stale tab's write is checked by, and a Push that saved everything locally
    not reading as "Nothing pushed"."""
    js = (Path(__file__).resolve().parent.parent / "pipeline" / "app" / "static" / "app.js"
          ).read_text(encoding="utf-8")
    change = js[js.index("async function changeStatus("):js.index("function updatePushButton(")]
    assert "company: job.company" in change and "role: job.role" in change
    assert "url: job.posting_url" in change and "req: job.req_id" in change
    # What a Push says is pushDoneText; the click handler after it shows it.
    push = js[js.index("function pushDoneText("):]
    push = push[:push.index("// ── browser-agent handoff")]
    assert "pushDoneText(r)" in push[push.index('els.pushBtn.addEventListener("click"'):]
    assert "r.saved_locally" in push and "doesn't have yet" in push
    # A save that failed is a disk problem, not a row that matched nothing.
    assert "r.save_failed" in push and "couldn't be saved" in push
    assert "r.warning" in push
    # A failed Push may have merged an artifact and saved local changes first.
    assert "await loadJobs()" in push[push.index("catch (e)"):]
    refresh = js[js.index('refreshBtn.addEventListener("click"'):]
    refresh = refresh[:refresh.index("runBtn.addEventListener(")]
    assert "r.kept_statuses" in refresh and "r.requeued" in refresh and "r.warning" in refresh
    # Reports copied in from Export Reports are said; reports still missing and
    # a failed export are not (nobody on a board can act on either).
    assert "r.backfilled" in refresh and "from your " in refresh and "report export" in refresh
    assert "r.missing_reports" not in refresh and "r.backfill_warning" not in refresh


def test_set_status_rejects_unknown(client):
    r = client.post("/api/status", json={"num": "1", "status": "Bogus"})
    assert r.status_code == 400
    assert "Unknown status" in r.json()["detail"]


def test_refresh_offline_keeps_local_intact(client, mocker):
    # No credits / gh error: Refresh must not wipe or alter the local tracker —
    # the user keeps working against the last-synced data.
    from pipeline.app import server
    local_apps = server._career_ops_local() / "data" / "applications.md"
    before = local_apps.read_text(encoding="utf-8")
    mocker.patch.object(server.gh, "latest_successful_run",
                        side_effect=server.gh.GhError("billing limit reached"))
    r = client.post("/api/refresh")
    assert r.status_code == 502
    assert "last-synced" in r.json()["detail"]
    assert local_apps.read_text(encoding="utf-8") == before


def test_load_eval_system_prompt_uses_profile_master(tmp_path, monkeypatch):
    # The UI add-job eval must resolve the living PROFILE.md exactly like
    # --evaluate-batch (add_job's parity contract), not the stale seeds.
    career_ops = tmp_path / "career-ops"
    (career_ops / "config").mkdir(parents=True)
    (career_ops / "cv.md").write_text("MYCV_XYZ", encoding="utf-8")
    (career_ops / "config" / "profile.yml").write_text("PROFILEYAML_XYZ", encoding="utf-8")
    handoff_dir = tmp_path / "handoff"
    handoff_dir.mkdir()
    (handoff_dir / "PROFILE.md").write_text("LIVING MASTER PROFILE", encoding="utf-8")
    monkeypatch.setenv("CAREER_OPS_PATH", str(career_ops))
    monkeypatch.setenv("HANDOFF_OUT_DIR", str(handoff_dir))

    from pipeline.app import server
    prompt = server._load_eval_system_prompt()
    assert "LIVING MASTER PROFILE" in prompt
    assert "MYCV_XYZ" not in prompt          # master supersedes the seeds on the UI path too


def test_template_status_reports_available(client, mocker):
    from pipeline.app import server
    asked = mocker.patch.object(server.self_update, "update_available",
                                return_value={"available": True, "template_sha": "abc123"})
    r = client.get("/api/template/status")
    assert r.status_code == 200
    asked.assert_called_once_with(server.ROOT)      # the clone this UI runs from
    assert r.json() == {"available": True, "template_sha": "abc123"}


def test_template_update_success(client, mocker):
    from pipeline.app import server
    mocker.patch.object(server.self_update, "apply_update",
                        return_value={"ok": True, "updated": True})
    r = client.post("/api/template/update")
    assert r.status_code == 200
    assert r.json()["updated"] is True


def test_template_update_conflict_returns_409(client, mocker):
    from pipeline.app import server
    mocker.patch.object(server.self_update, "apply_update",
                        return_value={"ok": False, "conflict": True, "error": "merge conflict"})
    r = client.post("/api/template/update")
    assert r.status_code == 409
    assert "conflict" in r.json()["detail"].lower()


def test_reset_requires_confirm(client, mocker):
    from pipeline.app import server
    rj = mocker.patch.object(server.reset, "reset_job_search")
    r = client.post("/api/reset", json={"confirm": "nope"})
    assert r.status_code == 400
    rj.assert_not_called()   # nothing wiped without the exact confirmation


def test_reset_runs_and_clears_cloud(client, mocker):
    from pipeline.app import server
    rj = mocker.patch.object(server.reset, "reset_job_search", return_value={"removed": ["a"], "count": 1})
    cc = mocker.patch.object(server.reset, "clear_cloud_caches", return_value={"deleted": ["pipeline-state-v1-1"]})
    r = client.post("/api/reset", json={"confirm": "RESET", "clear_cloud": True})
    assert r.status_code == 200
    rj.assert_called_once()
    cc.assert_called_once()
    assert r.json()["cloud"]["deleted"] == ["pipeline-state-v1-1"]


def test_reset_local_only(client, mocker):
    from pipeline.app import server
    mocker.patch.object(server.reset, "reset_job_search", return_value={"removed": []})
    cc = mocker.patch.object(server.reset, "clear_cloud_caches")
    r = client.post("/api/reset", json={"confirm": "RESET", "clear_cloud": False})
    assert r.status_code == 200
    cc.assert_not_called()


def test_reset_waits_for_no_refresh_or_push(client, mocker):
    """A pull that read the tracker before the wipe writes it back after —
    old local-only rows and all — with the cloud tracker copy and the override
    files the reset just deleted. The hourly refresh makes that a real race."""
    from pipeline.app import server
    rj = mocker.patch.object(server.reset, "reset_job_search", return_value={"removed": []})
    assert state_sync._sync_lock.acquire(blocking=False)
    try:
        r = client.post("/api/reset", json={"confirm": "RESET", "clear_cloud": False})
    finally:
        state_sync._sync_lock.release()
    assert r.status_code == 409 and "nothing was reset" in r.json()["detail"]
    rj.assert_not_called()
    assert client.post("/api/reset", json={"confirm": "RESET",
                                           "clear_cloud": False}).status_code == 200


def test_reset_succeeds_even_if_cloud_clear_fails(client, mocker):
    from pipeline.app import server
    mocker.patch.object(server.reset, "reset_job_search", return_value={"removed": []})
    mocker.patch.object(server.reset, "clear_cloud_caches",
                        side_effect=server.gh.GhError("not authenticated"))
    r = client.post("/api/reset", json={"confirm": "RESET", "clear_cloud": True})
    assert r.status_code == 200
    assert "cloud_error" in r.json()


def test_status_write_on_a_recheck_closed_row_carries_a_by_hand_mark(client):
    """A person's Discard after a re-check Discard read as the re-check's —
    bridge let the re-post through and the merge bounced it (#163). The write
    now leaves a by-hand mark, through the same channel Push carries."""
    from pipeline.app import data, server
    apps = server._career_ops() / "data" / "applications.md"
    apps.write_text(apps.read_text(encoding="utf-8").replace(
        "| APPLY |", "| APPLY — Closed 2026-09-06 (liveness re-check: HTTP 404) |"), encoding="utf-8")
    assert client.post("/api/status", json={"num": "1", "status": "Discarded"}).status_code == 200
    override = data.load_status_overrides()["1"]
    assert data.override_status(override) == "Discarded"
    note = data.override_note(override)
    assert note.startswith("Set Discarded ") and note.endswith("(by hand)")
    assert client.get("/api/jobs").json()["rows"][0]["status_canonical"] == "Discarded"


def test_an_evaluator_skip_reaches_the_board_and_a_status_write_lifts_it(client):
    """#183: the row field the UI tags by is on /api/jobs, and a person setting
    the status of a Skip-decided row by hand leaves the mark that overrules the
    model, through the same override + Push channel the Closed-mark case uses."""
    from pipeline.app import data, server
    apps = server._career_ops() / "data" / "applications.md"
    apps.write_text(apps.read_text(encoding="utf-8").replace(
        "| APPLY |", "| https://x.example/1 — Decision: Skip — SKIP weak |"), encoding="utf-8")
    assert client.get("/api/jobs").json()["rows"][0]["skip_decided"] is True
    assert client.post("/api/status", json={"num": "1", "status": "Interview"}).status_code == 200
    note = data.override_note(data.load_status_overrides()["1"])
    assert note.startswith("Set Interview ") and note.endswith("(by hand)")


def test_rewriting_a_skip_rows_own_status_is_the_lift(client):
    """#183: a tagged row is Evaluated, so the lift the UI offers is a write of
    the status the row already has. The endpoint takes it and records the mark,
    which Push then carries — a same-status write is not a no-op here."""
    from pipeline.app import data, server
    apps = server._career_ops() / "data" / "applications.md"
    text = apps.read_text(encoding="utf-8").replace(
        "| APPLY |", "| https://x.example/1 — Decision: Skip — SKIP weak |")
    apps.write_text(text, encoding="utf-8")
    row = client.get("/api/jobs").json()["rows"][0]
    assert row["skip_decided"] is True and row["status_canonical"] == "Evaluated"
    assert client.post("/api/status", json={"num": "1", "status": "Evaluated"}).status_code == 200
    value = data.load_status_overrides()["1"]
    assert data.override_status(value) == "Evaluated"
    note = data.override_note(value)
    assert note.startswith("Set Evaluated ") and note.endswith("(by hand)")
    # What edit-tracker applies in the cloud: the status unchanged, the mark on.
    pushed, changed = data.apply_cloud_overrides(text, {"1": value})
    assert changed == 1 and not data.parse_applications_text(pushed)[0]["skip_decided"]
    # …and the board shows it at once: the pending overlay applies the mark's
    # effect, not just the status, so the tag goes when the card is moved.
    assert client.get("/api/jobs").json()["rows"][0]["skip_decided"] is False


def test_a_landed_lift_is_caught_up_after_a_later_re_eval_joins_onto_it():
    """The cloud appends the mark at the END of the cell and merge-tracker joins
    the next re-evaluation straight onto it with "; " — the mark is then no
    longer a clause of its own, and an exact-clause test held the entry (and
    pinned the card's status) for good."""
    from pipeline.app import data
    mark = "Set Evaluated 2026-11-24 (by hand)"
    notes = (f"https://x.example/1 — Work location: On-site Dallas, TX — Decision: Skip"
             f" — SKIP weak — {mark}; Re-eval 2026-11-25 (2.0→2.1): req 1 — APPLY")
    assert data.note_landed(notes, mark)
    assert not data.note_landed(notes, "Set Evaluated 2026-11-30 (by hand)")   # a later lift
    assert not data.note_landed(notes, "")


def test_a_pushed_lift_holds_until_the_tracker_carries_its_mark(client, monkeypatch):
    """After Push the pending override is gone and the status already matches,
    so a status-only overlay dropped the lift at once and the tag came back
    until the next artifact. The pushed entry keeps its note and is caught up
    only when the row carries it."""
    from pipeline import state_sync
    _pulled_before()
    from pipeline.app import data, server
    apps = server._career_ops() / "data" / "applications.md"
    skip_text = apps.read_text(encoding="utf-8").replace(
        "| APPLY |", "| https://x.example/1 — Decision: Skip — SKIP weak |")
    apps.write_text(skip_text, encoding="utf-8")
    client.post("/api/status", json={"num": "1", "status": "Evaluated"})
    value = data.load_status_overrides()["1"]
    monkeypatch.setattr(state_sync.gh, "latest_successful_run", lambda *a, **k: None)
    monkeypatch.setattr(state_sync.gh, "trigger_workflow", lambda *a: None)
    assert client.post("/api/push-status").status_code == 200
    assert data.load_status_overrides() == {}
    kept = state_sync.load_pushed_overrides()["1"]
    assert (data.override_status(kept), data.override_note(kept)) == (
        "Evaluated", data.override_note(value))                     # note kept
    assert client.get("/api/jobs").json()["rows"][0]["skip_decided"] is False
    assert state_sync.load_pushed_overrides()["1"] == kept           # not caught up yet
    # The next artifact carries the mark: caught up, and the parser agrees.
    landed, _ = data.apply_cloud_overrides(skip_text, {"1": value})
    apps.write_text(landed, encoding="utf-8")
    assert client.get("/api/jobs").json()["rows"][0]["skip_decided"] is False
    assert "1" not in state_sync.load_pushed_overrides()


def test_an_ordinary_drag_stays_unmarked(client):
    """No Notes mark — and the row's identity rides along, so the change follows
    the row through a Refresh's renumbering."""
    from pipeline.app import data
    client.post("/api/status", json={"num": "1", "status": "Applied"})
    assert data.load_status_overrides()["1"] == {"status": "Applied", "company": "Acme", "role": "Eng"}


def test_push_status_400_when_nothing_pending(client):
    r = client.post("/api/push-status")
    assert r.status_code == 400


def test_push_status_refreshes_applies_and_dispatches(client, tmp_path, mocker):
    from pipeline.app import server
    # Pending change: mark role #1 Applied.
    client.post("/api/status", json={"num": "1", "status": "Applied"})

    # Fresh base from "the cloud" — includes a NEW row #2 the local copy lacks,
    # to prove the refresh-before-write guard preserves cloud-added rows.
    fresh = tmp_path / "fresh" / "pipeline-output-9"
    (fresh / "data").mkdir(parents=True)
    (fresh / "reports").mkdir(parents=True)
    (fresh / "data" / "applications.md").write_text(
        "# Applications Tracker\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 1 | 2026-05-27 | Acme | Eng | 4.2/5 | Evaluated | ❌ | [001](reports/001-acme.md) | APPLY |\n"
        "| 2 | 2026-05-28 | NewCo | Dev | 3.9/5 | Evaluated | ❌ | [002](reports/002-newco.md) | new |\n",
        encoding="utf-8",
    )
    mocker.patch.object(server.gh, "latest_successful_run", return_value={"databaseId": 9})
    mocker.patch.object(server.gh, "download_artifact", return_value=fresh)
    trigger = mocker.patch.object(server.gh, "trigger_workflow")

    r = client.post("/api/push-status")
    assert r.status_code == 200
    body = r.json()
    assert body["pushed"] == 1
    assert body["base"] == "refreshed"

    # edit-tracker was dispatched with a status_overrides_json payload.
    trigger.assert_called_once()
    wf, fields = trigger.call_args.args[0], trigger.call_args.args[1]
    assert wf == state_sync.EDIT_WORKFLOW
    import json
    overrides = json.loads(fields["status_overrides_json"])
    assert nameless(overrides) == {"1": "Applied"}

    # Pending cleared after a successful push.
    assert client.get("/api/jobs").json()["pending"] == 0


def test_push_carries_a_recheck_mark_to_the_cloud(client, mocker):
    """A Discard the local re-check minted reached the cloud as a bare status
    — a person's Discard, which the cloud never reopens — and the next Refresh
    erased the mark here too (#163). The mark rides in the payload, and the
    board keeps it beside the status, to know the change has arrived (#316)."""
    import json
    from pipeline import state_sync
    _pulled_before()
    from pipeline.app import data, server
    mark = "Closed 2026-09-06 (liveness re-check: HTTP 404)"
    local_apps = server._career_ops_local() / "data" / "applications.md"
    data.record_status_changes(local_apps, [("1", "Discarded", "Acme", "Eng")], notes={"1": mark})
    mocker.patch.object(server.gh, "latest_successful_run", return_value=None)   # offline: local base
    trigger = mocker.patch.object(server.gh, "trigger_workflow")

    assert client.post("/api/push-status").status_code == 200
    payload = json.loads(trigger.call_args.args[1]["status_overrides_json"])
    assert nameless(payload) == {"1": {"status": "Discarded", "note": mark}}
    assert json.loads(state_sync.PUSHED_OVERRIDES_FILE.read_text(encoding="utf-8")) == {
        "1": {"status": "Discarded", "note": mark}}
    assert client.get("/api/jobs").json()["rows"][0]["status_canonical"] == "Discarded"


def test_pushed_change_survives_post_push_reload_and_refresh(client, tmp_path, mocker):
    """A pushed status must stay visible across the post-push board reload AND a
    later Refresh, until a genuinely fresh pipeline run incorporates it. The bug:
    push edits the downloaded artifact copy, so the post-push /api/jobs reload
    self-cleans the pushed-override bridge against a copy push itself changed —
    and the next Refresh (re-downloading the still-unchanged cloud artifact) then
    shows the status reverting (it 'vanishes')."""
    from pipeline.app import server
    import json

    def artifact(name):
        # The cloud tracker still shows #1 as Evaluated (it hasn't incorporated
        # the pushed change yet — that happens on the next pipeline run).
        d = tmp_path / name / "pipeline-output-9"
        (d / "data").mkdir(parents=True)
        (d / "data" / "applications.md").write_text(
            "# Applications Tracker\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 1 | 2026-05-27 | Acme | Eng | 4.2/5 | Evaluated | ❌ | [001](reports/001-acme.md) | APPLY |\n",
            encoding="utf-8")
        return d

    client.post("/api/status", json={"num": "1", "status": "Applied"})
    mocker.patch.object(server.gh, "latest_successful_run", return_value={"databaseId": 9})
    mocker.patch.object(server.gh, "download_artifact", return_value=artifact("push"))
    mocker.patch.object(server.gh, "trigger_workflow")
    assert client.post("/api/push-status").json()["pushed"] == 1

    client.get("/api/jobs")  # the UI reloads the board right after a push

    # User clicks Refresh to check the remote — re-downloads the (unchanged) artifact.
    mocker.patch.object(server.gh, "download_artifact", return_value=artifact("refresh"))
    client.post("/api/refresh")

    rows = {r["num"]: r for r in client.get("/api/jobs").json()["rows"]}
    assert rows["1"]["status_canonical"] == "Applied"        # must NOT have vanished
    pushed = json.loads((tmp_path / ".ui-cache" / "pushed-overrides.json").read_text())
    assert pushed == {"1": "Applied"}                        # bridge retained until a fresh run


def test_push_status_falls_back_to_local_when_refresh_fails(client, mocker):
    from pipeline.app import server
    _pulled_before()
    client.post("/api/status", json={"num": "1", "status": "Interview"})
    # No runs available → refresh can't produce a fresh base.
    mocker.patch.object(server.gh, "latest_successful_run", return_value=None)
    trigger = mocker.patch.object(server.gh, "trigger_workflow")

    r = client.post("/api/push-status")
    assert r.status_code == 200
    assert r.json()["base"] == "local"
    import json
    overrides = json.loads(trigger.call_args.args[1]["status_overrides_json"])
    assert nameless(overrides) == {"1": "Interview"}


@pytest.mark.parametrize("setting, sends", [(None, False), ("", False), ("false", False), ("true", True), ("1", True)])
def test_a_refresh_sends_what_is_waiting_only_when_told_to(client, monkeypatch, setting, sends):
    from pipeline import state_sync
    if setting is None:
        monkeypatch.delenv(state_sync.PUSH_ON_REFRESH_ENV, raising=False)
    else:
        monkeypatch.setenv(state_sync.PUSH_ON_REFRESH_ENV, setting)
    asked = []
    monkeypatch.setattr(state_sync, "refresh", lambda co, *, send: asked.append(send) or {"rows": 1})
    assert client.post("/api/refresh").status_code == 200 and asked == [sends]


def test_push_status_surfaces_gh_error(client, mocker):
    from pipeline.app import server
    _pulled_before()
    client.post("/api/status", json={"num": "1", "status": "Applied"})
    mocker.patch.object(server.gh, "latest_successful_run", return_value=None)
    mocker.patch.object(server.gh, "trigger_workflow",
                        side_effect=server.gh.GhError("edit-tracker.yml not found"))
    r = client.post("/api/push-status")
    assert r.status_code == 502
    assert "edit-tracker" in r.json()["detail"]
    # The edit stays pending so it can be re-pushed once credits return.
    assert client.get("/api/jobs").json()["pending"] == 1


def _fresh_base_with_acme(tmp_path):
    """A cloud base containing only Acme/Eng (row 1) — used to make foreign-
    identity overrides resolve (Acme) or not (anything else)."""
    fresh = tmp_path / "fresh" / "pipeline-output-9"
    (fresh / "data").mkdir(parents=True)
    (fresh / "data" / "applications.md").write_text(
        "# Applications Tracker\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 1 | 2026-05-27 | Acme | Eng | 4.2/5 | Evaluated | ❌ | [001](reports/001-acme.md) | x |\n",
        encoding="utf-8")
    return fresh


def test_push_clears_unresolved_discards_but_keeps_other_unresolved(client, tmp_path, mocker):
    """An unresolved DISCARD override (a closed role absent from the cloud
    tracker) is dropped on push — it's already applied locally, a closed role
    won't reappear to match later, and the cloud's own recheck is the backstop.
    An unresolved non-Discard (e.g. Applied) is still KEPT for a later push."""
    from pipeline.app import server, data
    import json
    data.record_status_override("1", "Applied", company="Acme", role="Eng")          # resolves
    data.record_status_override("90", "Discarded", company="GhostCo", role="Closed")  # unresolved Discard
    data.record_status_override("91", "Applied", company="OtherCo", role="Dev")       # unresolved non-Discard

    mocker.patch.object(server.gh, "latest_successful_run", return_value={"databaseId": 9})
    mocker.patch.object(server.gh, "download_artifact", return_value=_fresh_base_with_acme(tmp_path))
    mocker.patch.object(server.gh, "trigger_workflow")

    body = client.post("/api/push-status").json()
    assert body["pushed"] == 1            # Acme/Eng resolved + dispatched
    assert body["unresolved"] == 1        # only the kept Applied (91) — NOT the Discard
    remaining = json.loads(data.STATUS_OVERRIDES_FILE.read_text(encoding="utf-8"))
    assert set(remaining) == {"91"}       # 1 pushed+cleared, 90 (Discard) cleared, 91 kept


def test_push_clears_unresolved_discards_when_nothing_resolves(client, tmp_path, mocker):
    """The real-world case: only unresolved Discards, none match the cloud base.
    They're still cleared (not kept forever to nag every push) and no empty
    edit-tracker run is dispatched."""
    from pipeline.app import server, data
    import json
    data.record_status_override("90", "Discarded", company="GhostCo", role="Closed")

    mocker.patch.object(server.gh, "latest_successful_run", return_value={"databaseId": 9})
    mocker.patch.object(server.gh, "download_artifact", return_value=_fresh_base_with_acme(tmp_path))
    trigger = mocker.patch.object(server.gh, "trigger_workflow")

    body = client.post("/api/push-status").json()
    assert body["pushed"] == 0
    assert body["unresolved"] == 0        # the stale Discard was cleared, not kept
    assert json.loads(data.STATUS_OVERRIDES_FILE.read_text(encoding="utf-8")) == {}
    trigger.assert_not_called()           # nothing resolved → no dispatch


# ── Onboarding (Phase 3) ───────────────────────────────────────────────────

def test_onboard_status_reports_readiness(client, mocker):
    from pipeline.app import server
    mocker.patch.object(server.gh, "current_repo", return_value="me/private")
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.gh, "list_secret_names", return_value=[
        "SEARCH_CONFIG_B64", "RESUME_TXT_B64", "CV_MD_B64", "PROFILE_YML_B64", "GEMINI_API_KEY",
    ])
    r = client.get("/api/onboard/status")
    assert r.status_code == 200
    body = r.json()
    assert body["repo"] == "me/private"
    assert body["ready"] is True
    # What makes the wizard's API-key field optional. Edit mode used to imply
    # it; now any configured copy enters edit mode, including one that has
    # never written a secret, so the wizard has to be told (#145).
    assert body["has_provider"] is True


def test_onboard_status_not_ready_without_provider(client, mocker):
    from pipeline.app import server
    mocker.patch.object(server.gh, "current_repo", return_value="me/private")
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.gh, "list_secret_names", return_value=[
        "SEARCH_CONFIG_B64", "RESUME_TXT_B64", "CV_MD_B64", "PROFILE_YML_B64",
    ])
    body = client.get("/api/onboard/status").json()
    assert body["ready"] is False
    assert body["has_provider"] is False


def _onboard_post(client, form, with_resume=True):
    """POST the wizard. `with_resume=False` is the edit-mode path, where the
    wizard attaches nothing and the server keeps whatever is on disk."""
    import json as _json
    files = ({"resume": ("resume.pdf", b"%PDF-1.4 fake", "application/pdf")}
             if with_resume else None)
    return client.post("/api/onboard", files=files, data={"form": _json.dumps(form)})


def test_onboard_writes_secrets_on_private_repo(client, tmp_path, mocker):
    from pipeline.app import server
    mocker.patch.object(server, "ROOT", tmp_path)  # don't write into the real repo
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.gh, "current_repo", return_value="me/private")
    mocker.patch.object(server.onboard, "extract_resume_text", return_value="resume text body")
    gen = mocker.patch.object(server.onboard, "run_generation", return_value={"ok": True})
    mocker.patch.object(server.onboard, "collect_secret_blobs", return_value={
        "SEARCH_CONFIG_B64": "AA", "RESUME_TXT_B64": "BB",
        "CV_MD_B64": "CC", "PROFILE_YML_B64": "DD", "PROFILE_MD_B64": "EE",
    })
    set_secret = mocker.patch.object(server.gh, "set_secret")
    set_var = mocker.patch.object(server.gh, "set_variable")

    r = _onboard_post(client, {"name": "Jane", "provider": "gemini",
                               "api_key": "key-123", "batch_model": "gemini-2.5-flash"})
    assert r.status_code == 200
    written = r.json()["secrets_written"]
    assert "GEMINI_API_KEY" in written and "PROFILE_YML_B64" in written
    # Provider key written with the raw key; artifact secret with the blob.
    set_secret.assert_any_call("GEMINI_API_KEY", "key-123")
    set_secret.assert_any_call("PROFILE_YML_B64", "DD")
    set_var.assert_any_call("BATCH_PROVIDER", "gemini")
    set_var.assert_any_call("BATCH_MODEL", "gemini-2.5-flash")
    # Resume artifacts persisted under the (patched) ROOT.
    assert (tmp_path / "resumes" / "resume.pdf").exists()
    assert (tmp_path / "resumes" / "resume.txt").read_text(encoding="utf-8") == "resume text body"
    gen.assert_called_once()


def test_onboard_saves_docx_under_real_extension(client, tmp_path, mocker):
    """A DOCX import is persisted as resumes/resume.docx (not resume.pdf), so it
    doubles as the apply-stage tailoring source. resume.txt is written too."""
    import json as _json
    from pipeline.app import server
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.gh, "current_repo", return_value="me/private")
    mocker.patch.object(server.onboard, "extract_resume_text", return_value="docx body")
    mocker.patch.object(server.onboard, "run_generation", return_value={"ok": True})
    mocker.patch.object(server.onboard, "collect_secret_blobs", return_value={
        "SEARCH_CONFIG_B64": "AA", "RESUME_TXT_B64": "BB",
        "CV_MD_B64": "CC", "PROFILE_YML_B64": "DD",
    })
    mocker.patch.object(server.gh, "set_secret")
    mocker.patch.object(server.gh, "set_variable")

    r = client.post(
        "/api/onboard",
        files={"resume": ("Jane_Resume.docx", b"PK\x03\x04 fake-docx",
                          "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        data={"form": _json.dumps({"name": "Jane", "provider": "gemini", "api_key": "k"})},
    )
    assert r.status_code == 200, r.json()
    assert (tmp_path / "resumes" / "resume.docx").exists()
    assert not (tmp_path / "resumes" / "resume.pdf").exists()
    assert (tmp_path / "resumes" / "resume.txt").read_text(encoding="utf-8") == "docx body"


def test_onboard_reupload_retires_stale_sibling_formats(client, tmp_path, mocker):
    """Review bug: re-onboarding with a new format left the OLD resume.pdf on
    disk, and the filter's pdf-first probe kept scoring against it forever
    (split-brain: scoring used the stale PDF, tailoring the new DOCX). The
    latest upload must be THE resume — siblings are deleted."""
    import json as _json
    from pipeline.app import server
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.gh, "current_repo", return_value="me/private")
    mocker.patch.object(server.onboard, "extract_resume_text", return_value="docx body")
    mocker.patch.object(server.onboard, "run_generation", return_value={"ok": True})
    mocker.patch.object(server.onboard, "collect_secret_blobs", return_value={
        "SEARCH_CONFIG_B64": "AA", "RESUME_TXT_B64": "BB",
        "CV_MD_B64": "CC", "PROFILE_YML_B64": "DD",
    })
    mocker.patch.object(server.gh, "set_secret")
    mocker.patch.object(server.gh, "set_variable")

    (tmp_path / "resumes").mkdir()
    (tmp_path / "resumes" / "resume.pdf").write_bytes(b"%PDF-1.4 stale old resume")

    r = client.post(
        "/api/onboard",
        files={"resume": ("Jane_Resume.docx", b"PK\x03\x04 fake-docx",
                          "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        data={"form": _json.dumps({"name": "Jane", "provider": "gemini", "api_key": "k"})},
    )
    assert r.status_code == 200, r.json()
    assert (tmp_path / "resumes" / "resume.docx").exists()
    assert not (tmp_path / "resumes" / "resume.pdf").exists()   # stale sibling retired


def test_onboard_extracts_the_on_disk_resume_when_no_txt_sidecar(
        client, tmp_path, mocker, monkeypatch):
    """The submit-side half of the step-0 gate fix (#145): a copy set up outside
    the wizard has resumes/resume.docx but no resume.txt, so edit mode would let
    it reach Submit and then 400. Extract what the filter stage already scores
    against instead of demanding a re-upload of a file we can read."""
    from pipeline.app import server
    monkeypatch.delenv("RESUME_PATH", raising=False)
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.gh, "current_repo", return_value="me/private")
    mocker.patch.object(server.gh, "set_secret")
    mocker.patch.object(server.gh, "set_variable")
    mocker.patch.object(server.onboard, "collect_secret_blobs", return_value={})
    gen = mocker.patch.object(server.onboard, "run_generation", return_value={"ok": True})
    from pipeline import resume_text as rt
    mocker.patch.object(rt, "extract_resume_text", return_value="Jane Dev\nEngineer")

    (tmp_path / "resumes").mkdir()
    (tmp_path / "resumes" / "resume.docx").write_bytes(b"PK fake")

    r = _onboard_post(client, {"name": "Jane"}, with_resume=False)
    assert r.status_code == 200, r.json()
    # resume.txt is what RESUME_TXT_B64 ships, so it has to exist afterwards.
    assert (tmp_path / "resumes" / "resume.txt").read_text(encoding="utf-8").startswith("Jane Dev")
    assert gen.call_args[0][1]["resumeText"].startswith("Jane Dev")


def test_onboard_still_refuses_when_no_resume_exists_anywhere(
        client, tmp_path, mocker, monkeypatch):
    from pipeline.app import server
    monkeypatch.delenv("RESUME_PATH", raising=False)
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    r = _onboard_post(client, {"name": "Jane"}, with_resume=False)
    assert r.status_code == 400
    assert "No resume on file" in r.json()["detail"]


def test_onboard_refuses_public_repo(client, tmp_path, mocker):
    from pipeline.app import server
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server.gh, "repo_visibility", return_value="PUBLIC")
    set_secret = mocker.patch.object(server.gh, "set_secret")
    r = _onboard_post(client, {"provider": "gemini", "api_key": "k"})
    assert r.status_code == 409
    assert "PUBLIC" in r.json()["detail"]
    set_secret.assert_not_called()  # wrote nothing


def test_onboard_rejects_unknown_provider(client, mocker):
    from pipeline.app import server
    # provider validated before any gh call
    r = _onboard_post(client, {"provider": "bogus", "api_key": "k"})
    assert r.status_code == 400
    assert "Unknown provider" in r.json()["detail"]


def test_onboard_rejects_unreadable_pdf(client, tmp_path, mocker):
    from pipeline.app import server
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.onboard, "extract_resume_text",
                        side_effect=Exception("not a pdf"))
    r = _onboard_post(client, {"provider": "gemini", "api_key": "k"})
    assert r.status_code == 400
    assert r.json()["detail"].startswith("Couldn't read that résumé")


def test_onboard_parse_resume_autofills_from_text(client, mocker):
    from pipeline.app import server
    # Mock PDF extraction; parse_resume_info runs for real on the text.
    mocker.patch.object(
        server.onboard, "extract_resume_text",
        return_value="Jane Dev\njane@example.com | Dallas, TX | github.com/janedev\n",
    )
    r = client.post("/api/onboard/parse-resume?filename=resume.pdf", content=b"%PDF-1.4 fake")
    assert r.status_code == 200
    info = r.json()
    assert info["name"] == "Jane Dev"
    assert info["email"] == "jane@example.com"
    assert info["location"] == "Dallas, TX"
    assert info["github"] == "github.com/janedev"


def test_onboard_parse_resume_rejects_unreadable_pdf(client, mocker):
    from pipeline.app import server
    mocker.patch.object(server.onboard, "extract_resume_text",
                        side_effect=Exception("not a pdf"))
    r = client.post("/api/onboard/parse-resume?filename=resume.pdf", content=b"%PDF junk")
    assert r.status_code == 400
    assert r.json()["detail"].startswith("Couldn't read that résumé")


def test_onboard_load_config_returns_null_when_no_sidecar(client, tmp_path, mocker):
    # First-time setup: nothing configured, no resume. UI should treat this
    # as "fresh wizard, nothing to prefill".
    from pipeline.app import server
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server, "_career_ops", return_value=tmp_path / "career-ops")
    r = client.get("/api/onboard/load-config")
    assert r.status_code == 200
    body = r.json()
    assert body["form"] is None
    assert body["configured"] is False
    assert body["has_resume"] is False


def test_onboard_load_config_reads_a_copy_configured_without_the_wizard(
        client, tmp_path, mocker, monkeypatch):
    # The bug this endpoint carried (#145): a copy set up by setup-profile.mjs
    # or by hand has no sidecar, so it read as first-time forever — every field
    # blank, and a step-0 resume gate nothing could satisfy.
    from pipeline.app import server
    co = tmp_path / "career-ops"
    (co / "config").mkdir(parents=True)
    (co / "config" / "profile.yml").write_text(
        "candidate:\n  full_name: Jane Dev\n", encoding="utf-8")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "search.yml").write_text(
        "searches:\n  - location: Dallas, TX\n    results_wanted: 40\n", encoding="utf-8")
    (tmp_path / "resumes").mkdir()
    (tmp_path / "resumes" / "resume.docx").write_bytes(b"PK fake")
    monkeypatch.delenv("RESUME_PATH", raising=False)
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server, "_career_ops", return_value=co)

    body = client.get("/api/onboard/load-config").json()
    assert body["configured"] is True
    assert body["has_resume"] is True
    assert body["form"]["name"] == "Jane Dev"
    assert body["form"]["locations"] == "Dallas, TX"
    assert body["form"]["results_wanted"] == "40"


def test_onboard_load_config_does_not_prefill_an_unconfigured_copy(
        client, tmp_path, mocker, monkeypatch):
    """setup.sh copies search.example.yml to config/search.yml before the user
    has answered anything. Deriving from it unconditionally showed a first-time
    user the demo's Toronto passes and "senior, manager" roles-to-avoid as their
    own answers — with no edit-mode banner, since nothing is configured — and a
    Save would have written a search they never asked for."""
    from pipeline.app import server
    repo = Path(__file__).resolve().parent.parent
    monkeypatch.delenv("RESUME_PATH", raising=False)
    (tmp_path / "config").mkdir()
    shutil.copy(repo / "config" / "search.example.yml", tmp_path / "config" / "search.yml")
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server, "_career_ops", return_value=tmp_path / "career-ops")

    body = client.get("/api/onboard/load-config").json()
    assert body["configured"] is False
    assert body["form"] is None
    assert body["search_detail_at_risk"] == []


def test_onboard_load_config_has_resume_honours_resume_path(
        client, tmp_path, mocker, monkeypatch):
    # A resume under a non-default name with RESUME_PATH pointing at it is what
    # the filter stage scores against, so the wizard must not call it absent.
    from pipeline.app import server
    odd = tmp_path / "docs" / "cv.pdf"
    odd.parent.mkdir(parents=True)
    odd.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setenv("RESUME_PATH", "docs/cv.pdf")
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server, "_career_ops", return_value=tmp_path / "career-ops")
    assert client.get("/api/onboard/load-config").json()["has_resume"] is True


def test_onboard_load_config_returns_saved_payload(client, tmp_path, mocker, monkeypatch):
    # After a successful onboard, the sidecar is written and load returns it
    # so the wizard can prefill — minus the self-ID fields a sidecar saved
    # before #227 still carries. has_resume reflects the persisted PDF —
    # RESUME_PATH is cleared because it outranks the probe and a developer's own
    # .env would otherwise decide the answer.
    from pipeline.app import server
    import json as _json
    monkeypatch.delenv("RESUME_PATH", raising=False)
    mocker.patch.object(server, "ROOT", tmp_path)
    (tmp_path / ".ui-cache").mkdir()
    (tmp_path / ".ui-cache" / "onboarding.json").write_text(
        _json.dumps({"name": "Jane", "results_wanted": 5, "sites": ["indeed"],
                     **RETIRED_FORM_VALUES}),
        encoding="utf-8",
    )
    (tmp_path / "resumes").mkdir()
    (tmp_path / "resumes" / "resume.pdf").write_bytes(b"%PDF-1.4 fake")
    r = client.get("/api/onboard/load-config")
    assert r.status_code == 200
    body = r.json()
    assert body["form"] == {"name": "Jane", "results_wanted": 5, "sites": ["indeed"]}
    assert body["has_resume"] is True


def test_onboard_writes_sidecar_after_successful_submit(client, tmp_path, mocker):
    # The sidecar mirrors what the wizard will need to prefill — every field
    # the user submitted, minus the API key (which lives only in Secrets).
    from pipeline.app import server
    import json as _json
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.gh, "current_repo", return_value="me/private")
    mocker.patch.object(server.onboard, "extract_resume_text", return_value="resume text")
    mocker.patch.object(server.onboard, "run_generation", return_value={"ok": True})
    mocker.patch.object(server.onboard, "collect_secret_blobs", return_value={
        "SEARCH_CONFIG_B64": "AA", "RESUME_TXT_B64": "BB",
        "CV_MD_B64": "CC", "PROFILE_YML_B64": "DD",
    })
    mocker.patch.object(server.gh, "set_secret")
    mocker.patch.object(server.gh, "set_variable")
    r = _onboard_post(client, {"name": "Jane", "provider": "gemini",
                               "api_key": "supersecret",
                               "results_wanted": 5, "sites": ["indeed"]})
    assert r.status_code == 200
    sidecar = tmp_path / ".ui-cache" / "onboarding.json"
    assert sidecar.exists()
    saved = _json.loads(sidecar.read_text(encoding="utf-8"))
    # API key MUST be excluded so the sidecar is safe on disk.
    assert "api_key" not in saved
    # Everything else round-trips so the next wizard visit can prefill.
    assert saved["name"] == "Jane"
    assert saved["results_wanted"] == 5
    assert saved["provider"] == "gemini"


def test_onboard_reuses_existing_resume_when_none_uploaded(client, tmp_path, mocker):
    # Edit-mode flow: the user is tweaking config and didn't re-upload the
    # resume. Server reuses resumes/resume.txt instead of erroring out.
    from pipeline.app import server
    import json as _json
    mocker.patch.object(server, "ROOT", tmp_path)
    resumes = tmp_path / "resumes"
    resumes.mkdir()
    (resumes / "resume.pdf").write_bytes(b"%PDF-1.4 prior")
    (resumes / "resume.txt").write_text("existing resume text", encoding="utf-8")
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.gh, "current_repo", return_value="me/private")
    # extract_resume_text MUST NOT be called — we're reusing the .txt directly.
    extract = mocker.patch.object(server.onboard, "extract_resume_text",
                                  side_effect=AssertionError("unexpected PDF extract"))
    build = mocker.patch.object(server.onboard, "build_onboarding_json",
                                wraps=server.onboard.build_onboarding_json)
    mocker.patch.object(server.onboard, "run_generation", return_value={"ok": True})
    mocker.patch.object(server.onboard, "collect_secret_blobs", return_value={
        "SEARCH_CONFIG_B64": "AA", "RESUME_TXT_B64": "BB",
        "CV_MD_B64": "CC", "PROFILE_YML_B64": "DD",
    })
    mocker.patch.object(server.gh, "set_secret")
    mocker.patch.object(server.gh, "set_variable")

    # Post WITHOUT a resume file — just the form.
    r = client.post("/api/onboard", data={"form": _json.dumps({"results_wanted": 5})})
    assert r.status_code == 200, r.json()
    extract.assert_not_called()
    # The persisted resume text was the one fed to the generator.
    _, kwargs_payload = build.call_args.args, build.call_args.kwargs
    # build_onboarding_json(form, resume_text) — positional.
    assert build.call_args.args[1] == "existing resume text"


def test_onboard_errors_when_no_resume_anywhere(client, tmp_path, mocker):
    # First-time setup with no PDF upload AND no persisted resume: clear error.
    from pipeline.app import server
    import json as _json
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    r = client.post("/api/onboard", data={"form": _json.dumps({})})
    assert r.status_code == 400
    assert "resume" in r.json()["detail"].lower()


def test_onboard_skips_provider_key_write_when_api_key_blank(client, tmp_path, mocker):
    # Edit-mode flow: user changed search settings but didn't re-paste their
    # API key. Provider/key writes should be skipped; artifact writes proceed.
    from pipeline.app import server
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.gh, "current_repo", return_value="me/private")
    mocker.patch.object(server.onboard, "extract_resume_text", return_value="resume text")
    mocker.patch.object(server.onboard, "run_generation", return_value={"ok": True})
    mocker.patch.object(server.onboard, "collect_secret_blobs", return_value={
        "SEARCH_CONFIG_B64": "AA", "RESUME_TXT_B64": "BB",
        "CV_MD_B64": "CC", "PROFILE_YML_B64": "DD",
    })
    set_secret = mocker.patch.object(server.gh, "set_secret")
    set_var = mocker.patch.object(server.gh, "set_variable")
    r = _onboard_post(client, {"provider": "gemini", "api_key": ""})  # blank key
    assert r.status_code == 200
    written = r.json()["secrets_written"]
    # Artifact secrets written; provider key NOT.
    assert "PROFILE_YML_B64" in written
    assert "GEMINI_API_KEY" not in written
    # No provider/model variable writes either — nothing changed there.
    for call in set_secret.call_args_list:
        assert call.args[0] != "GEMINI_API_KEY"
    for call in set_var.call_args_list:
        assert call.args[0] != "BATCH_PROVIDER"


class TestStaticNoCache:
    """SPA assets must revalidate every load (no-cache), so a UI change isn't
    masked by a stale cached app.js/onboard.js until a manual hard refresh."""

    def test_spa_asset_no_cache(self, client):
        r = client.get("/app.js")
        assert r.status_code == 200
        assert "no-cache" in r.headers.get("cache-control", "").lower()

    def test_onboard_html_no_cache(self, client):
        r = client.get("/onboard")
        assert r.status_code == 200
        assert "no-cache" in r.headers.get("cache-control", "").lower()


# ── Agent CLI: the registry reaches the wizard, and the bridge button ────────

class TestAgentCliSurface:
    """The wizard's CLI choice is pipeline/agent_cli.py's registry rendered, not
    a second list. `name`/`available` stay because onboard.js read those first;
    the tier fields are what let the select say "free" or "paid" and quote the
    real cost, which is the whole point of choosing between them."""

    def test_providers_payload_carries_every_registry_field(self, client):
        from pipeline import agent_cli
        body = client.get("/api/onboard/providers").json()
        tools = body["cli_tools"]
        assert [c["id"] for c in tools] == list(agent_cli.AGENT_CLIS)
        for c in tools:
            reg = agent_cli.AGENT_CLIS[c["id"]]
            assert c["name"] == reg.id            # the old field, still read
            assert c["available"] == c["installed"]
            assert (c["label"], c["tier"]) == (reg.label, reg.tier)
            assert c["tier_note"] == reg.tier_note
            assert c["install_hint"] == reg.install_hint
            # The words onboard.js appends for a CLI --batch can't run (#187).
            assert c["batch_note"] == ("" if reg.batch else agent_cli.APPLY_ONLY_LABEL)
        assert [c["id"] for c in tools if c["default"]] == [agent_cli.DEFAULT_CLI]

    def test_providers_payload_carries_the_submit_policies(self, client):
        from pipeline import handoff
        body = client.get("/api/onboard/providers").json()
        policies = body["submit_policies"]
        assert [p["id"] for p in policies] == list(handoff.SUBMIT_POLICIES)
        assert all(p["gloss"] == handoff.SUBMIT_POLICIES[p["id"]] for p in policies)
        assert [p["id"] for p in policies if p["default"]] == [handoff.DEFAULT_SUBMIT_POLICY]
        # What the wizard prefills the select with, so a hand-set .env shows.
        assert body["current"]["handoff_submit_policy"] == handoff.submit_policy()

    def test_providers_payload_carries_the_free_tier_recommendation(self, client):
        """The cloud model placeholder promises a specific model for a blank
        box; it is computed from the limits table, so the payload has to carry
        the same call onboard_submit writes rather than a string in the markup."""
        from pipeline import gemini_limits
        body = client.get("/api/onboard/providers").json()
        assert body["free_tier_recommendation"] == (gemini_limits.batch_recommendation() or "")

    def test_register_bridge_uses_the_registry(self, client, mocker):
        from pipeline.app import server
        reg = mocker.patch.object(server.agent_cli, "register_playwright_mcp",
                                  return_value="Registered playwright with OpenCode.")
        r = client.post("/api/agent-cli/register", json={"cli": "claude"})
        assert r.status_code == 200, r.text
        assert r.json()["cli"] == "claude"
        assert r.json()["message"] == "Registered playwright with OpenCode."
        assert reg.call_args[0][0] is server.agent_cli.AGENT_CLIS["claude"]

    def test_register_bridge_defaults_to_the_resolved_cli(self, client, mocker):
        from pipeline.app import server
        mocker.patch.object(server.agent_cli, "register_playwright_mcp", return_value="ok")
        r = client.post("/api/agent-cli/register", json={})
        assert r.status_code == 200, r.text
        assert r.json()["cli"] == server.agent_cli.resolve_cli().id

    def test_known_clis_is_the_registry(self):
        """The save endpoint's vocabulary. It is the one registry mirror the
        endpoint ENFORCES, so a reverted literal list would 400 a CLI the
        wizard's own select offers, and nothing else here would notice."""
        from pipeline import agent_cli
        from pipeline.app import server
        assert server._KNOWN_CLIS == list(agent_cli.AGENT_CLIS)

    @pytest.mark.parametrize("cli_id", list(agent_cli.AGENT_CLIS))
    def test_save_accepts_every_registry_cli(self, client, tmp_path, mocker, cli_id):
        from pipeline.app import server
        mocker.patch.object(server, "ROOT", tmp_path)
        r = client.post("/api/onboard/local-config",
                        json={"batch_provider": "", "batch_model": "", "batch_cli": cli_id})
        assert r.status_code == 200, r.text
        assert f"BATCH_CLI={cli_id}" in (tmp_path / ".env").read_text(encoding="utf-8")

    def test_register_bridge_rejects_an_unknown_cli(self, client, mocker):
        from pipeline.app import server
        reg = mocker.patch.object(server.agent_cli, "register_playwright_mcp")
        r = client.post("/api/agent-cli/register", json={"cli": "notacli"})
        assert r.status_code == 400
        assert "notacli" in r.json()["detail"]
        reg.assert_not_called()

    def test_register_bridge_answers_a_non_object_server_map_with_a_message(
            self, client, mocker, monkeypatch, tmp_path):
        """The real registry, not a mock: `{"mcp": "x"}` in OpenCode's file
        used to raise out of the merge, so the button got a 500 for a file the
        message can tell the person how to fix (#224)."""
        mocker.patch("pipeline.agent_cli.shutil.which", side_effect=_which({"opencode"}))
        monkeypatch.setenv(agent_cli.XDG_CONFIG_HOME_ENV, str(tmp_path / "xdg"))
        # Hermetic: no Playwright browsers dir from the real home is globbed.
        monkeypatch.setenv(agent_cli.BROWSERS_PATH_ENV, str(tmp_path / "absent"))
        cfg = tmp_path / "xdg" / "opencode" / "opencode.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text('{"mcp": "x"}', encoding="utf-8")
        r = client.post("/api/agent-cli/register", json={"cli": "opencode"})
        assert r.status_code == 200, r.text
        assert r.json()["cli"] == "opencode"
        assert "left it alone" in r.json()["message"]
        assert cfg.read_text(encoding="utf-8") == '{"mcp": "x"}'


class TestSubmitPolicySave:
    """The Local step writes HANDOFF_SUBMIT_POLICY into .env. Aliases are
    accepted because the env reader accepts them, but the CANONICAL id is what
    lands — the README, the kickoff prompt and the work-order header all render
    from the value in the file."""

    def _save(self, client, **kw):
        payload = {"batch_provider": "", "batch_model": "", "batch_cli": ""}
        payload.update(kw)
        return client.post("/api/onboard/local-config", json=payload)

    def test_canonical_id_is_written(self, client, tmp_path, mocker):
        from pipeline import handoff
        from pipeline.app import server
        mocker.patch.object(server, "ROOT", tmp_path)
        r = self._save(client, handoff_submit_policy="submit-all")
        assert r.status_code == 200, r.text
        env = (tmp_path / ".env").read_text(encoding="utf-8")
        assert f"{handoff.SUBMIT_POLICY_ENV}=submit-all" in env

    def test_an_alias_is_written_as_the_canonical_id(self, client, tmp_path, mocker):
        from pipeline import handoff
        from pipeline.app import server
        mocker.patch.object(server, "ROOT", tmp_path)
        r = self._save(client, handoff_submit_policy="easy-apply")
        assert r.status_code == 200, r.text
        env = (tmp_path / ".env").read_text(encoding="utf-8")
        assert f"{handoff.SUBMIT_POLICY_ENV}=stop-before-submit" in env

    def test_an_absent_policy_leaves_the_key_alone(self, client, tmp_path, mocker):
        """The Provider step posts here too, and it does not show this select.
        An absent field must not overwrite what the Local step saved — a blank
        one would, which is why the field is `None`-means-absent like its
        neighbours rather than carried through from a select that may still be
        showing its static first option."""
        from pipeline import handoff
        from pipeline.app import server
        mocker.patch.object(server, "ROOT", tmp_path)
        assert self._save(client, handoff_submit_policy="submit-all").status_code == 200
        assert self._save(client).status_code == 200
        env = (tmp_path / ".env").read_text(encoding="utf-8")
        assert f"{handoff.SUBMIT_POLICY_ENV}=submit-all" in env

    def test_unknown_policy_is_refused(self, client, tmp_path, mocker):
        from pipeline.app import server
        mocker.patch.object(server, "ROOT", tmp_path)
        r = self._save(client, handoff_submit_policy="yolo")
        assert r.status_code == 400
        assert "yolo" in r.json()["detail"]


# ── Daily digest + cloud free-tier defaults (the wizard's cloud half) ────────

def _digest_form(**kw):
    form = {"name": "Jane", "provider": "gemini", "api_key": "key-123"}
    form.update(kw)
    return form


@pytest.fixture
def cloud_wizard(client, tmp_path, mocker):
    """The wizard's submit path with gh stubbed: returns the two recorders so a
    test can assert on exactly what reached the repo."""
    from pipeline.app import server
    mocker.patch.object(server, "ROOT", tmp_path)
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.gh, "current_repo", return_value="me/private")
    mocker.patch.object(server.onboard, "extract_resume_text", return_value="resume text")
    mocker.patch.object(server.onboard, "run_generation", return_value={"ok": True})
    mocker.patch.object(server.onboard, "collect_secret_blobs", return_value={
        "SEARCH_CONFIG_B64": "AA", "RESUME_TXT_B64": "BB",
        "CV_MD_B64": "CC", "PROFILE_YML_B64": "DD",
    })
    return {
        "client": client,
        "set_secret": mocker.patch.object(server.gh, "set_secret"),
        "set_variable": mocker.patch.object(server.gh, "set_variable"),
    }


def _vars_written(recorder):
    return {c.args[0]: c.args[1] for c in recorder.call_args_list}


def _secrets_written(recorder):
    return {c.args[0]: c.args[1] for c in recorder.call_args_list}


class TestDigestSecrets:
    """Delivery is a secret, so it is write-only: the wizard can offer to
    replace it and can report that one exists, and nothing more. A blank field
    therefore has to mean KEEP — the same rule as the API key — or every
    revisit to change the minimum score would silently unhook the digest."""

    def test_non_blank_fields_are_written_under_the_digest_names(self, cloud_wizard):
        r = _onboard_post(cloud_wizard["client"], _digest_form(
            digest_discord_webhook="https://discord.com/api/webhooks/1/tok",
            digest_email_to="jane@example.com",
            digest_smtp_host="smtp.example.com",
            digest_smtp_port="587",
            digest_smtp_user="jane@example.com",
            digest_smtp_pass="app-pass",
        ))
        assert r.status_code == 200, r.text
        written = _secrets_written(cloud_wizard["set_secret"])
        assert written["DIGEST_DISCORD_WEBHOOK"] == "https://discord.com/api/webhooks/1/tok"
        assert written["DIGEST_EMAIL_TO"] == "jane@example.com"
        assert written["DIGEST_SMTP_PASS"] == "app-pass"
        assert "DIGEST_DISCORD_WEBHOOK" in r.json()["secrets_written"]

    def test_blank_fields_keep_the_existing_secret(self, cloud_wizard):
        from pipeline import daily_digest
        r = _onboard_post(cloud_wizard["client"], _digest_form(
            digest_discord_webhook="", digest_email_to=""))
        assert r.status_code == 200, r.text
        written = _secrets_written(cloud_wizard["set_secret"])
        assert not [n for n in written if n in daily_digest.SECRET_VARS]

    def test_status_reports_each_channel_from_the_secrets_that_run_it(self, client, mocker):
        from pipeline.app import server
        mocker.patch.object(server.gh, "current_repo", return_value="me/private")
        mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
        mocker.patch.object(server.gh, "list_variables", return_value={})
        mocker.patch.object(server.gh, "list_secret_names", return_value=[
            "GEMINI_API_KEY", "DIGEST_DISCORD_WEBHOOK", "DIGEST_EMAIL_TO"])
        body = client.get("/api/onboard/status").json()
        assert body["has_digest_discord"] is True
        # Email needs an address AND a host — an address alone sends nowhere.
        assert body["has_digest_email"] is False

    def test_status_reports_email_once_both_halves_exist(self, client, mocker):
        from pipeline.app import server
        mocker.patch.object(server.gh, "current_repo", return_value="me/private")
        mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
        mocker.patch.object(server.gh, "list_variables", return_value={})
        mocker.patch.object(server.gh, "list_secret_names", return_value=[
            "DIGEST_EMAIL_TO", "DIGEST_SMTP_HOST"])
        body = client.get("/api/onboard/status").json()
        assert body["has_digest_email"] is True
        assert body["has_digest_discord"] is False

    def test_status_carries_the_readable_variables_for_edit_mode(self, client, mocker):
        from pipeline.app import server
        mocker.patch.object(server.gh, "current_repo", return_value="me/private")
        mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
        mocker.patch.object(server.gh, "list_secret_names", return_value=[])
        mocker.patch.object(server.gh, "list_variables",
                            return_value={"DIGEST_MIN_SCORE": "4.5"})
        body = client.get("/api/onboard/status").json()
        assert body["variables"]["DIGEST_MIN_SCORE"] == "4.5"

    def test_status_survives_a_gh_that_cannot_list_variables(self, client, mocker):
        from pipeline.app import server
        mocker.patch.object(server.gh, "current_repo", return_value="me/private")
        mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
        mocker.patch.object(server.gh, "list_secret_names", return_value=[])
        mocker.patch.object(server.gh, "list_variables",
                            side_effect=server.gh.GhError("no gh"))
        body = client.get("/api/onboard/status").json()
        assert body["variables"] == {}


class TestDigestAndUpdateVariables:
    """The thresholds and the weekly-update box are repository VARIABLES, not
    secrets: readable, so edit mode can show them, and defaulted in the
    workflow, so a blank field must write nothing and leave that default."""

    def test_thresholds_are_written_when_filled(self, cloud_wizard):
        r = _onboard_post(cloud_wizard["client"], _digest_form(
            digest_min_score="4.5", digest_limit="25"))
        assert r.status_code == 200, r.text
        written = _vars_written(cloud_wizard["set_variable"])
        assert written["DIGEST_MIN_SCORE"] == "4.5"
        assert written["DIGEST_LIMIT"] == "25"

    def test_blank_thresholds_leave_the_workflow_default(self, cloud_wizard):
        r = _onboard_post(cloud_wizard["client"], _digest_form(
            digest_min_score="", digest_limit=""))
        assert r.status_code == 200, r.text
        written = _vars_written(cloud_wizard["set_variable"])
        assert "DIGEST_MIN_SCORE" not in written and "DIGEST_LIMIT" not in written

    def test_weekly_update_box_writes_the_exact_gate_value(self, cloud_wizard):
        """update-from-template.yml's schedule proceeds only on the string
        "true", so the checked box has to write exactly that."""
        r = _onboard_post(cloud_wizard["client"], _digest_form(auto_update_weekly="yes"))
        assert r.status_code == 200, r.text
        assert _vars_written(cloud_wizard["set_variable"])["AUTO_UPDATE_FROM_TEMPLATE"] == "true"

    def test_unticking_weekly_update_writes_something_other_than_true(self, cloud_wizard):
        """An unticked box must overwrite an earlier "true" rather than be
        absent — leaving the variable standing would keep merging every Monday
        after the user said stop."""
        r = _onboard_post(cloud_wizard["client"], _digest_form(auto_update_weekly="no"))
        assert r.status_code == 200, r.text
        assert _vars_written(cloud_wizard["set_variable"])["AUTO_UPDATE_FROM_TEMPLATE"] != "true"

    def test_a_form_that_never_mentions_the_box_leaves_it_alone(self, cloud_wizard):
        r = _onboard_post(cloud_wizard["client"], _digest_form())
        assert r.status_code == 200, r.text
        assert "AUTO_UPDATE_FROM_TEMPLATE" not in _vars_written(cloud_wizard["set_variable"])


class TestCloudFreeTierDefaults:
    """A blank model on Gemini is not the provider default. PROVIDER_DEFAULTS'
    Flash row is ~20 requests a day on a free key — a 180-role daily exhausts it
    before the first coffee — so a blank box resolves to the fastest row in the
    limits table that covers a normal day, computed, never a baked string."""

    def test_blank_gemini_model_resolves_to_the_recommendation(self, cloud_wizard):
        from pipeline import gemini_limits
        r = _onboard_post(cloud_wizard["client"], _digest_form(batch_model=""))
        assert r.status_code == 200, r.text
        written = _vars_written(cloud_wizard["set_variable"])
        assert written["BATCH_MODEL"] == gemini_limits.batch_recommendation()

    def test_an_explicit_model_is_written_as_given(self, cloud_wizard):
        r = _onboard_post(cloud_wizard["client"], _digest_form(batch_model="gemini-2.5-flash"))
        assert r.status_code == 200, r.text
        assert _vars_written(cloud_wizard["set_variable"])["BATCH_MODEL"] == "gemini-2.5-flash"

    def test_another_provider_with_a_blank_model_writes_none(self, cloud_wizard):
        r = _onboard_post(cloud_wizard["client"],
                          _digest_form(provider="openai", batch_model=""))
        assert r.status_code == 200, r.text
        assert "BATCH_MODEL" not in _vars_written(cloud_wizard["set_variable"])

    def test_free_tier_flag_and_limits_reach_the_cloud(self, cloud_wizard):
        import json as _json
        r = _onboard_post(cloud_wizard["client"], _digest_form(
            gemini_free_tier="yes",
            gemini_limits={"gemini-3.1-flash-lite": {"rpm": 15, "tpm": 250000, "rpd": 500}}))
        assert r.status_code == 200, r.text
        written = _vars_written(cloud_wizard["set_variable"])
        assert written["GEMINI_FREE_TIER"] == "true"
        assert _json.loads(written["GEMINI_LIMITS_JSON"]) == {
            "gemini-3.1-flash-lite": {"rpm": 15, "tpm": 250000, "rpd": 500}}

    def test_unticking_the_free_tier_clears_the_variable(self, cloud_wizard):
        r = _onboard_post(cloud_wizard["client"], _digest_form(gemini_free_tier="no"))
        assert r.status_code == 200, r.text
        assert _vars_written(cloud_wizard["set_variable"])["GEMINI_FREE_TIER"] == ""

    def test_no_limits_written_when_every_box_is_blank(self, cloud_wizard):
        r = _onboard_post(cloud_wizard["client"], _digest_form(
            gemini_free_tier="yes", gemini_limits={"gemini-3.1-flash-lite": None}))
        assert r.status_code == 200, r.text
        assert "GEMINI_LIMITS_JSON" not in _vars_written(cloud_wizard["set_variable"])

    def test_a_non_gemini_provider_writes_no_gemini_variables(self, cloud_wizard):
        r = _onboard_post(cloud_wizard["client"], _digest_form(
            provider="openai", gemini_free_tier="yes"))
        assert r.status_code == 200, r.text
        written = _vars_written(cloud_wizard["set_variable"])
        assert "GEMINI_FREE_TIER" not in written and "GEMINI_LIMITS_JSON" not in written

    def test_a_blank_key_re_points_nothing(self, cloud_wizard):
        """WHICH provider the cloud calls, and with what, is only rewritten
        against a key the user just pasted: `has_provider` is true for ANY
        provider secret, so the select can read `gemini` on a copy whose cloud
        actually runs on something else, and an edit-mode revisit that changed
        only the search settings must not re-point it."""
        r = _onboard_post(cloud_wizard["client"], _digest_form(api_key=""))
        assert r.status_code == 200, r.text
        written = _vars_written(cloud_wizard["set_variable"])
        for name in ("BATCH_PROVIDER", "BATCH_MODEL"):
            assert name not in written

    def test_a_blank_key_still_carries_the_free_tier_answer(self, cloud_wizard):
        """...but the free-tier answer is NOT gated on the key, and that
        asymmetry is the whole cloud half of the feature. Edit mode is the
        normal path once a provider secret exists — the box is default-CHECKED
        and the key field legitimately blank — so gating it meant almost every
        real Save wrote nothing, and the daily ran a free key unpaced into the
        429 the box exists to prevent while the wizard reported success.
        GEMINI_FREE_TIER only decides whether Gemini calls are paced and
        capped; it re-points nothing."""
        import json as _json
        r = _onboard_post(cloud_wizard["client"], _digest_form(
            api_key="", gemini_free_tier="yes",
            gemini_limits={"gemini-3.1-flash-lite": {"rpm": 15, "tpm": 250000, "rpd": 500}}))
        assert r.status_code == 200, r.text
        written = _vars_written(cloud_wizard["set_variable"])
        assert written["GEMINI_FREE_TIER"] == "true"
        assert _json.loads(written["GEMINI_LIMITS_JSON"]) == {
            "gemini-3.1-flash-lite": {"rpm": 15, "tpm": 250000, "rpd": 500}}

    def test_a_blank_key_on_another_provider_writes_no_gemini_variables(self, cloud_wizard):
        """The gate that stayed: the flag is Gemini's, so a copy whose cloud
        provider is OpenAI gets nothing from this path either way."""
        r = _onboard_post(cloud_wizard["client"], _digest_form(
            provider="openai", api_key="", gemini_free_tier="yes"))
        assert r.status_code == 200, r.text
        written = _vars_written(cloud_wizard["set_variable"])
        assert "GEMINI_FREE_TIER" not in written and "GEMINI_LIMITS_JSON" not in written


# ── LAN mode ────────────────────────────────────────────────────────────────

def _basic(password, user="phone"):
    import base64
    return {"Authorization": "Basic " + base64.b64encode(
        f"{user}:{password}".encode()).decode()}


LAN_PASSWORD = "a-long-passphrase"
LAN_PEER = ("192.168.1.20", 51234)
LOOPBACK_PEER = ("127.0.0.1", 51234)


@pytest.fixture
def lan(client, monkeypatch):
    """LAN mode turned on over the same tmp career-ops the `client` fixture
    builds. UI_LAN / UI_PASSWORD / UI_ALLOWED_HOSTS are read from os.environ at
    REQUEST time, so setting them here reaches the guard without another
    reload — and `testserver` is in the allowed set because that is the Host
    TestClient sends."""
    from pipeline.app import server
    monkeypatch.setenv(server.UI_LAN_ENV, "1")
    monkeypatch.setenv(server.UI_PASSWORD_ENV, LAN_PASSWORD)
    monkeypatch.setenv(server.UI_ALLOWED_HOSTS_ENV, "testserver,192.168.1.10")

    class _Lan:
        module = server
        auth = _basic(LAN_PASSWORD)

        def peer(self, addr):
            return TestClient(server.app, client=addr, headers=dict(self.auth))

    return _Lan()


class TestLanStartupRefusal:
    """The password is not optional under UI_LAN, and this is the half of the
    refusal the shell wrapper cannot make: run-ui.sh checks the exported
    environment, this module has also loaded .env. Neither alone covers both
    ways a user sets a variable."""

    def test_import_refuses_when_the_password_is_empty(self, monkeypatch):
        import importlib
        from pipeline.app import server
        monkeypatch.setenv(server.UI_LAN_ENV, "1")
        # Empty rather than deleted: load_dotenv(override=False) would re-add a
        # deleted name from a developer's own .env mid-reload.
        monkeypatch.setenv(server.UI_PASSWORD_ENV, "")
        with pytest.raises(SystemExit) as e:
            importlib.reload(server)
        assert server.UI_PASSWORD_ENV in str(e.value)
        # Leave the module whole for whatever runs next.
        monkeypatch.setenv(server.UI_LAN_ENV, "")
        importlib.reload(server)


class TestLanBasicAuth:
    """Anyone on the network can reach the port, so every request carries the
    password — GETs included. The tracker is the thing being protected, and it
    is read with a GET."""

    def test_no_credentials_is_401_with_a_challenge(self, lan):
        c = TestClient(lan.module.app, client=LOOPBACK_PEER)
        r = c.get("/api/jobs")
        assert r.status_code == 401
        assert r.headers["www-authenticate"].startswith("Basic ")

    def test_a_wrong_password_is_401(self, lan):
        c = TestClient(lan.module.app, client=LOOPBACK_PEER,
                       headers=_basic("not-the-password"))
        assert c.get("/api/jobs").status_code == 401

    def test_any_username_with_the_right_password_is_accepted(self, lan):
        c = TestClient(lan.module.app, client=LAN_PEER,
                       headers=_basic(LAN_PASSWORD, user="whoever"))
        assert c.get("/api/jobs").status_code == 200

    def test_garbage_credentials_do_not_raise(self, lan):
        c = TestClient(lan.module.app, client=LAN_PEER,
                       headers={"Authorization": "Basic not-base64!!"})
        assert c.get("/api/jobs").status_code == 401


class TestLanPeerMatrix:
    """From the LAN the board is usable and nothing else is. The allowlist is
    three routes; everything else is loopback-only BY DEFAULT, so a POST route
    added next month is refused until someone adds it here on purpose.

    Loopback trust is itself opt-in (`UI_TRUST_LOOPBACK_PEER`), so the tests
    that exercise the admin side set it — run-ui.sh does the same under --lan,
    and a hosted instance behind a proxy deliberately does not."""

    def test_loopback_reaches_a_loopback_only_route(self, lan, monkeypatch):
        monkeypatch.setenv(lan.module.UI_TRUST_LOOPBACK_PEER_ENV, "1")
        c = lan.peer(LOOPBACK_PEER)
        r = c.post("/api/agent-cli/register", json={"cli": "notacli"})
        # 400 for the unknown id — the point is that the peer rule let it in.
        assert r.status_code == 400

    def test_the_board_is_reachable_from_the_lan(self, lan):
        c = lan.peer(LAN_PEER)
        r = c.post("/api/status", json={"num": "1", "status": "Applied"})
        assert r.status_code == 200, r.text

    def test_push_is_reachable_from_the_lan(self, lan):
        c = lan.peer(LAN_PEER)
        # 400 "nothing pending" is fine; 403 would mean the phone can move a
        # card and then never get it to the cloud.
        assert c.post("/api/push-status", json={}).status_code != 403

    def test_every_other_post_is_loopback_only(self, lan):
        from starlette.routing import Route
        c = lan.peer(LAN_PEER)
        checked = 0
        for route in lan.module.app.routes:
            if not isinstance(route, Route) or "POST" not in (route.methods or ()):
                continue
            if route.path in lan.module._LAN_MUTABLE or "{" in route.path:
                continue
            r = c.post(route.path, json={})
            assert r.status_code == 403, f"{route.path} -> {r.status_code}"
            assert "loopback-only" in r.json()["detail"], route.path
            checked += 1
        assert checked > 5, "the matrix stopped covering anything"

    @staticmethod
    def _stub_gh(lan, monkeypatch):
        """No live `gh`: unstubbed these spawn real subprocesses and download a
        real artifact on any machine with credentials, and `!= 403` passes
        whatever they do."""
        monkeypatch.setattr(lan.module.gh, "latest_successful_run", lambda *a, **k: None)

    def test_refresh_is_reachable_from_the_lan(self, lan, monkeypatch):
        """Without it the board is FROZEN for the only people this mode exists
        for — they would see whatever the server last synced and never the roles
        today's run found. Any status but 403 is fine here; offline/no-gh is a
        502 and that is still the route doing its job."""
        self._stub_gh(lan, monkeypatch)
        c = lan.peer(LAN_PEER)
        # 404 "no successful runs" is the stub talking — the route ran.
        assert c.post("/api/refresh", json={}).status_code == 404

    def test_the_lan_cannot_start_work_or_wipe_state(self, lan):
        """The three routes it CAN reach read or write the tracker. Spending,
        launching and destroying stay loopback-only — this is the line
        `_LAN_MUTABLE` draws, stated as a test so widening it again is a
        deliberate act."""
        c = lan.peer(LAN_PEER)
        registered = {r.path for r in lan.module.app.routes if hasattr(r, "path")}
        for path in ("/api/run", "/api/reset", "/api/jobs/add", "/api/handoff/build"):
            assert path in registered, f"{path} is not a route — this test would pass vacuously"
            r = c.post(path, json={})
            assert r.status_code == 403, f"{path} -> {r.status_code}"

    def test_reads_are_unrestricted_from_the_lan(self, lan):
        c = lan.peer(LAN_PEER)
        assert c.get("/api/jobs").status_code == 200
        assert c.get("/api/health").status_code == 200

    def test_lan_mutable_names_real_post_routes(self, lan):
        """A typo here would silently make the board unreachable from the phone
        — and, worse, read as if the rule were being applied."""
        from starlette.routing import Route
        posts = {r.path for r in lan.module.app.routes
                 if isinstance(r, Route) and "POST" in (r.methods or ())}
        assert lan.module._LAN_MUTABLE <= posts


class TestLanOriginAndHost:
    """Origin alone is not enough. A page the user opened elsewhere can send an
    Origin the guard likes only if it can also make the browser send this
    machine's Host — so both are checked, and they must agree."""

    def test_a_genuine_lan_request_is_accepted(self, lan):
        c = lan.peer(LAN_PEER)
        r = c.post("/api/status", json={"num": "1", "status": "Applied"},
                   headers={"Origin": "http://192.168.1.10:8000",
                            "Host": "192.168.1.10:8000"})
        assert r.status_code == 200, r.text

    def test_a_rebound_hostname_is_refused(self, lan):
        """The DNS-rebinding shape: a name the attacker controls, resolved to
        this machine, with the user's own credentials attached."""
        c = lan.peer(LAN_PEER)
        r = c.post("/api/status", json={"num": "1", "status": "Applied"},
                   headers={"Origin": "http://evil.example:8000",
                            "Host": "evil.example:8000"})
        assert r.status_code == 403
        assert "evil.example" in r.json()["detail"]

    def test_an_origin_that_disagrees_with_the_host_is_refused(self, lan):
        c = lan.peer(LAN_PEER)
        r = c.post("/api/status", json={"num": "1", "status": "Applied"},
                   headers={"Origin": "http://evil.example:8000",
                            "Host": "192.168.1.10:8000"})
        assert r.status_code == 403

    def test_a_port_mismatch_is_refused(self, lan):
        c = lan.peer(LAN_PEER)
        r = c.post("/api/status", json={"num": "1", "status": "Applied"},
                   headers={"Origin": "http://192.168.1.10:9999",
                            "Host": "192.168.1.10:8000"})
        assert r.status_code == 403

    def test_loopback_is_still_accepted_under_lan(self, lan):
        c = lan.peer(LOOPBACK_PEER)
        r = c.post("/api/status", json={"num": "1", "status": "Applied"},
                   headers={"Origin": "http://localhost:8000",
                            "Host": "localhost:8000"})
        assert r.status_code == 200, r.text

    def test_allowed_hosts_defaults_to_this_machine(self, lan, monkeypatch):
        """Unset, the set is computed once at startup from the machine's own
        names. It must never be empty of loopback, and it must never be a
        lookup at request time — so the computed set is cached."""
        monkeypatch.delenv(lan.module.UI_ALLOWED_HOSTS_ENV, raising=False)
        first = lan.module._allowed_hosts()
        assert lan.module._allowed_hosts() is first     # cached, not re-resolved
        assert not any(lan.module._is_loopback_host(h) for h in first)


class TestLanEnvExampleMirror:
    """.env.example is where a user learns a variable exists. The three LAN
    names are the ones a person has to set by hand (the launcher sets UI_LAN
    itself, but a user who exports it needs to know the password rule), so a
    name added to LAN_ENV_VARS and not documented is a feature nobody finds."""

    def test_every_lan_variable_is_documented(self):
        from pipeline.app import server
        text = (Path(__file__).resolve().parent.parent / ".env.example").read_text(
            encoding="utf-8")
        for name in server.LAN_ENV_VARS:
            assert name in text, name

    def test_the_password_rule_is_stated(self):
        text = (Path(__file__).resolve().parent.parent / ".env.example").read_text(
            encoding="utf-8")
        block = text[text.index("UI_LAN"):]
        assert "REQUIRED" in block

    def test_the_conftest_fallback_matches_the_constants(self):
        """conftest's autouse LAN fixture must not import server.py (that would
        re-run its load_dotenv over every other fixture's isolation), so it
        clears literals when the module is absent. This file has the module
        imported for real, so it is where the two can be compared."""
        from tests import conftest
        from pipeline.app import server
        assert conftest.LAN_ENV_FALLBACK == tuple(server.LAN_ENV_VARS)
        assert conftest.LAN_ENV_NAME_FALLBACK == server.UI_LAN_ENV


class TestProxiedLoopbackIsNotLocalAdmin:
    """Behind a reverse proxy the TCP peer is the proxy, so every request looks
    like 127.0.0.1 and the loopback-only routes — reset, a pipeline run, the
    route that writes repository SECRETS — open to anyone who can reach it.
    uvicorn rewrites the peer from X-Forwarded-For, so a correct proxy is safe;
    the common hand-written nginx block sets only X-Real-IP, which uvicorn does
    not read, and then NOTHING fails. A forwarded header on a loopback peer is
    therefore treated as remote."""

    @pytest.mark.parametrize("header", ["x-forwarded-for", "x-real-ip", "forwarded"])
    def test_a_forwarded_header_on_a_loopback_peer_is_refused(self, lan, monkeypatch, header):
        """Belt and braces: even WITH the opt-in, a forwarded header means the
        peer is a proxy — had the header been honoured the peer would not still
        be loopback."""
        monkeypatch.setenv(lan.module.UI_TRUST_LOOPBACK_PEER_ENV, "1")
        c = lan.peer(LOOPBACK_PEER)
        r = c.post("/api/reset", json={}, headers={header: "100.64.1.5"})
        assert r.status_code == 403, r.status_code
        assert "loopback-only" in r.json()["detail"]

    def test_a_genuine_local_request_still_works(self, lan, monkeypatch):
        """No proxy, no header, and the launcher's opt-in — the admin at the
        machine keeps full access."""
        monkeypatch.setenv(lan.module.UI_TRUST_LOOPBACK_PEER_ENV, "1")
        c = lan.peer(LOOPBACK_PEER)
        assert c.post("/api/reset", json={}).status_code != 403

    def test_without_the_opt_in_a_loopback_peer_is_not_the_admin(self, lan):
        """The default, and the case that matters: a bare `proxy_pass` sends NO
        forwarded header, so header-presence could never have caught it. Only
        refusing by default does."""
        c = lan.peer(LOOPBACK_PEER)
        r = c.post("/api/reset", json={})
        assert r.status_code == 403 and "loopback-only" in r.json()["detail"]

    def test_the_lan_allowlist_is_unaffected_by_the_rule(self, lan, monkeypatch):
        """A proxied peer must still be able to do the three things the board
        is for; otherwise the hosted deployment cannot work at all."""
        monkeypatch.setattr(lan.module.gh, "latest_successful_run", lambda *a, **k: None)
        monkeypatch.setenv(lan.module.UI_TRUST_LOOPBACK_PEER_ENV, "1")
        c = lan.peer(LOOPBACK_PEER)
        for path in sorted(lan.module._LAN_MUTABLE):
            r = c.post(path, json={}, headers={"x-forwarded-for": "100.64.1.5"})
            assert r.status_code != 403, f"{path} -> {r.status_code}"

    def test_the_refusal_names_what_is_allowed(self, lan):
        """Built from _LAN_MUTABLE, so the message cannot contradict the set."""
        c = lan.peer(LAN_PEER)
        detail = c.post("/api/reset", json={}).json()["detail"]
        for path in lan.module._LAN_MUTABLE:
            assert path in detail


# ── Owner mode ──────────────────────────────────────────────────────────────

OWNER_LOGIN = "octo-cat"
_MUTATING = ("POST", "PUT", "PATCH", "DELETE")


def _past_the_gate(c, path, headers=None):
    """POST a body FastAPI refuses (422) before any route code runs, so a test
    asking only "did the gate let this through" depends on nothing inside the
    route — Add-Job's internals are another change's to move."""
    return c.post(path, content=b"{",
                  headers={"content-type": "application/json", **(headers or {})})


def _mutating_routes(app):
    """Every (method, path) the app registers for a method the gate judges."""
    from starlette.routing import Route
    return sorted((m, r.path) for r in app.routes if isinstance(r, Route)
                  for m in (r.methods or ()) if m in _MUTATING)


def _asgi_request(headers, peer=LAN_PEER, method="POST", path="/api/jobs/add-async"):
    """A bare Starlette request, for what TestClient cannot send: httpx
    upper-cases every method and folds nothing, so a lowercase method or two
    headers of one name need the scope built by hand."""
    from starlette.requests import Request
    return Request({
        "type": "http", "method": method, "path": path, "root_path": "",
        "query_string": b"", "client": peer,
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers],
    })


@pytest.fixture
def owner(lan, monkeypatch):
    """Owner mode over the `lan` fixture. A request arrives the way nginx sends
    it — the board's password plus X-Millhand-Login — from a LAN address, which
    is what the peer becomes once uvicorn honours nginx's X-Forwarded-For. No
    provider is configured and _detect_provider says so, so a request that does
    get past the gate starts nothing."""
    server = lan.module
    monkeypatch.setenv(server.UI_REMOTE_OWNER_ENV, OWNER_LOGIN)
    monkeypatch.setattr(server, "_detect_provider", lambda *a, **k: None, raising=False)

    class _Owner:
        module = server
        auth = dict(lan.auth)
        header = server.OWNER_LOGIN_HEADER

        def client(self, login=OWNER_LOGIN, peer=LAN_PEER, **kw):
            headers = dict(self.auth)
            if login is not None:
                headers[self.header] = login
            return TestClient(server.app, client=peer, headers=headers, **kw)

    return _Owner()


class TestRemoteOwner:
    """UI_REMOTE_OWNER: a deployment that signs each person in before the board
    (nginx + oauth2-proxy) swaps in the board's password and sets
    X-Millhand-Login itself. The owner's login then reaches exactly the
    requests in _OWNER_MUTABLE on top of the LAN three; every other way of
    asking reaches the LAN three and no more. Default-deny is the property
    under test: a route is the owner's only once it is listed on purpose."""

    def test_the_owner_gets_past_the_gate_to_add_job(self, owner):
        r = _past_the_gate(owner.client(), "/api/jobs/add-async")
        assert r.status_code != 403, r.text
        assert "loopback-only" not in r.text

    def test_the_owner_keeps_the_lan_routes(self, owner):
        r = owner.client().post("/api/status", json={"num": "1", "status": "Applied"})
        assert r.status_code == 200, r.text

    def test_every_other_mutating_route_is_refused_to_the_owner(self, owner):
        server, c = owner.module, owner.client()
        checked = 0
        for method, path in _mutating_routes(server.app):
            if path in server._LAN_MUTABLE or (method, path) in server._OWNER_MUTABLE:
                continue
            # A path parameter gets a value, so a route added with one is still
            # covered rather than skipped.
            r = c.request(method, re.sub(r"\{[^}]*\}", "1", path), json={})
            assert r.status_code == 403, f"{method} {path} -> {r.status_code}"
            # One sentence for a signed-in person: nothing about loopback or
            # the port, neither of which is true on an owner board.
            assert r.json()["detail"] == "That isn't available on the hosted board.", path
            checked += 1
        assert checked > 10, "the matrix stopped covering anything"

    def test_the_admin_routes_stay_refused(self, owner):
        """The line _OWNER_MUTABLE draws, stated route by route so widening it
        is a deliberate act — several of these are meant to open later, each in
        its own change. The Setup wizard's Save, its two upload probes and its
        local settings are the owner's, and so are ▶ Run now, the re-check and
        an apply kit's build; the wizard's folder picker and the browser-bridge registration act on
        this server's own disk, so they are not, and nor does a local run."""
        registered = set(_mutating_routes(owner.module.app))
        c = owner.client()
        for method, path in [
            ("POST", "/api/reset"), ("POST", "/api/template/update"),
            ("POST", "/api/skills/launch"), ("POST", "/api/skills/run"),
            ("POST", "/api/onboard/pick-folder"), ("POST", "/api/agent-cli/register"),
            ("POST", "/api/run-local"), ("POST", "/api/run-local/cancel"),
            ("POST", "/api/local-search"), ("DELETE", "/api/local-search"),
            ("POST", "/api/handoff/build"), ("POST", "/api/jobs/add"),
        ]:
            assert (method, path) in registered, f"{method} {path} is not a route — vacuous"
            assert c.request(method, path, json={}).status_code == 403, f"{method} {path}"

    @pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "OPTIONS"])
    def test_only_the_listed_method_is_the_owners(self, owner, method):
        assert owner.client().request(method, "/api/jobs/add-async").status_code == 403

    @pytest.mark.parametrize("method", ["post", "Post"])
    def test_a_method_in_another_case_is_not_the_owners(self, owner, method):
        """The router compares a method as sent, so the gate does too: an
        upper-casing gate would judge a request the router then dispatches as
        something else."""
        server = owner.module
        req = _asgi_request([*owner.auth.items(), (owner.header, OWNER_LOGIN)])
        assert server._caller_may(req, "POST", "/api/jobs/add-async")     # the control
        assert not server._caller_may(req, method, "/api/jobs/add-async")

    @pytest.mark.parametrize("login", [None, "", "   ", "someone-else", "octo-cat-2",
                                       "octo", "octo-cat, octo-cat"])
    def test_any_other_login_is_refused(self, owner, login):
        r = _past_the_gate(owner.client(login=login), "/api/jobs/add-async")
        assert r.status_code == 403
        assert r.json()["detail"] == ("Only this board's owner can do that, and this "
                                      "sign-in isn't theirs. If it should be, ask whoever "
                                      "runs this server.")

    def test_two_login_headers_are_refused(self, owner):
        """The proxy sets its own over the client's, so two means something
        between them did not, and neither can be trusted to be the proxy's."""
        server = owner.module
        both = _asgi_request([*owner.auth.items(), (owner.header, OWNER_LOGIN),
                              (owner.header, OWNER_LOGIN)])
        assert not server._is_remote_owner(both)

    @pytest.mark.parametrize("login", ["OCTO-CAT", "Octo-Cat", "  octo-cat  "])
    def test_case_and_surrounding_space_do_not_matter(self, owner, login):
        """GitHub logins are case-insensitive, and the registry may hold one in
        another case than the proxy sends."""
        assert _past_the_gate(owner.client(login=login), "/api/jobs/add-async").status_code != 403

    def test_the_configured_login_matches_in_any_case(self, owner, monkeypatch):
        monkeypatch.setenv(owner.module.UI_REMOTE_OWNER_ENV, "Octo-Cat")
        assert _past_the_gate(owner.client(), "/api/jobs/add-async").status_code != 403

    def test_the_password_still_comes_first(self, owner):
        c = TestClient(owner.module.app, client=LAN_PEER,
                       headers={**_basic("not-the-password"), owner.header: OWNER_LOGIN})
        assert _past_the_gate(c, "/api/jobs/add-async").status_code == 401

    def test_without_owner_mode_the_header_grants_nothing(self, lan):
        c = TestClient(lan.module.app, client=LAN_PEER,
                       headers={**lan.auth, lan.module.OWNER_LOGIN_HEADER: OWNER_LOGIN})
        r = _past_the_gate(c, "/api/jobs/add-async")
        assert r.status_code == 403
        detail = r.json()["detail"]
        # Nothing about a hosted board on a board that is not one.
        assert "loopback-only" in detail and "hosted" not in detail and "owner" not in detail

    def test_a_proxied_loopback_peer_is_the_owner_and_not_the_admin(self, owner):
        """Without --forwarded-allow-ips nginx stays the TCP peer. The owner's
        login still counts, and loopback trust — refused at startup beside the
        owner — grants nothing."""
        c = owner.client(peer=LOOPBACK_PEER)
        fwd = {"x-forwarded-for": "100.64.1.5"}
        assert _past_the_gate(c, "/api/jobs/add-async", headers=fwd).status_code != 403
        assert c.post("/api/reset", json={}, headers=fwd).status_code == 403
        assert c.post("/api/reset", json={}).status_code == 403

    @pytest.mark.parametrize("path", [
        "/api/reset/", "/API/RESET", "//api/reset", "/api/reset%2F",
        "/api/jobs/add-async/", "/api/jobs//add-async", "/API/jobs/add-async",
        "/api/jobs/add-async/../../reset", "/api/jobs/add-async;/../../reset",
        "/api/jobs/add-async%2F..%2F..%2Freset",
    ])
    def test_another_spelling_is_refused(self, owner, path):
        """Every spelling but the exact one is refused. That is never a way in:
        the gate compares the path the router dispatches on, so a spelling the
        gate refuses is not one the router would have run as the owner route."""
        assert _past_the_gate(owner.client(), path).status_code == 403, path

    def test_a_spelling_the_router_decodes_to_the_owner_route_is_that_route(self, owner):
        """The other half of the same rule: the gate sees the decoded path the
        router matches, so the two cannot disagree in either direction."""
        assert _past_the_gate(owner.client(), "/api/jobs/add%2Dasync").status_code != 403

    def test_the_gate_judges_the_route_path_under_a_root_path(self, owner):
        """Behind a proxy that mounts the board under a prefix (uvicorn
        --root-path), scope["path"] keeps the prefix and the router strips it.
        The gate judges the stripped path, the route that will actually run."""
        c = owner.client(root_path="/board")
        assert _past_the_gate(c, "/board/api/jobs/add-async").status_code != 403
        assert c.post("/board/api/reset", json={}).status_code == 403
        assert c.post("/api/reset", json={}).status_code == 403


class TestRemoteOwnerStartupRefusal:
    """Each refusal is a deployment mistake that would otherwise run with
    rights nobody meant to grant, or refuse the owner every request with no
    hint why. Refusing at import puts the reason in the unit's journal."""

    @staticmethod
    def _env(server, case):
        lan = {server.UI_LAN_ENV: "1", server.UI_PASSWORD_ENV: "x",
               server.UI_ALLOWED_HOSTS_ENV: "testserver"}
        return {
            "no-lan": {server.UI_REMOTE_OWNER_ENV: OWNER_LOGIN},
            "with-loopback-trust": {**lan, server.UI_TRUST_LOOPBACK_PEER_ENV: "1",
                                    server.UI_REMOTE_OWNER_ENV: OWNER_LOGIN},
            "not-a-login": {**lan, server.UI_REMOTE_OWNER_ENV: "octo_cat"},
            "valid": {**lan, server.UI_REMOTE_OWNER_ENV: OWNER_LOGIN},
        }[case]

    @staticmethod
    def _reload_clean(server, monkeypatch, env):
        # Empty rather than deleted, for load_dotenv's sake (see
        # TestLanStartupRefusal), and reloaded so the module is whole for
        # whatever runs next.
        for name in env:
            monkeypatch.setenv(name, "")
        importlib.reload(server)

    @pytest.mark.parametrize("case, needle", [
        ("no-lan", "UI_LAN"),
        ("with-loopback-trust", "UI_TRUST_LOOPBACK_PEER"),
        ("not-a-login", "not a GitHub login"),
    ])
    def test_import_refuses(self, monkeypatch, case, needle):
        from pipeline.app import server
        env = self._env(server, case)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        try:
            with pytest.raises(SystemExit) as e:
                importlib.reload(server)
            assert needle in str(e.value)
        finally:
            self._reload_clean(server, monkeypatch, env)

    def test_a_valid_owner_starts_and_says_what_it_opens(self, monkeypatch, capsys):
        from pipeline.app import server
        env = self._env(server, "valid")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        try:
            importlib.reload(server)
            out = capsys.readouterr().out
            assert OWNER_LOGIN in out and "POST /api/jobs/add-async" in out
        finally:
            self._reload_clean(server, monkeypatch, env)

    @pytest.mark.parametrize("login", ["a", "A1", "octo-cat", "x-y-z", "a" * 39,
                                       "  octo-cat  "])
    def test_a_github_login_is_accepted(self, login):
        from pipeline.app import server
        env = {server.UI_LAN_ENV: "1", server.UI_PASSWORD_ENV: "x",
               server.UI_REMOTE_OWNER_ENV: login}
        assert server._remote_owner_refusal(env) is None

    @pytest.mark.parametrize("login", ["-octo", "octo-", "-", "octo_cat", "octo cat",
                                       "octo.cat", "octo@cat", "a" * 40, "ö"])
    def test_anything_else_is_refused(self, login):
        from pipeline.app import server
        env = {server.UI_LAN_ENV: "1", server.UI_PASSWORD_ENV: "x",
               server.UI_REMOTE_OWNER_ENV: login}
        assert "not a GitHub login" in (server._remote_owner_refusal(env) or "")

    def test_an_empty_owner_is_no_owner(self):
        """What conftest sets, and what an unset unit means: off, not refused."""
        from pipeline.app import server
        assert server._remote_owner_refusal({server.UI_REMOTE_OWNER_ENV: "  "}) is None


class TestRemoteOwnerEnv:
    """UI_REMOTE_OWNER belongs to the deployment that signs people in, never to
    .env, which is the person's own file and which the Setup wizard writes."""

    def test_the_conftest_fallback_matches_the_constants(self):
        """The same pin TestLanEnvExampleMirror makes for the LAN names."""
        from tests import conftest
        from pipeline.app import server
        assert conftest.DEPLOYMENT_ENV_FALLBACK == tuple(server.DEPLOYMENT_ENV_VARS)

    def test_deployment_names_are_not_a_persons(self):
        """LAN_ENV_VARS is what .env.example documents for a person to set."""
        from pipeline.app import server
        assert server.UI_REMOTE_OWNER_ENV in server.DEPLOYMENT_ENV_VARS
        assert server.UI_TRUST_LOOPBACK_PEER_ENV in server.DEPLOYMENT_ENV_VARS
        assert not set(server.DEPLOYMENT_ENV_VARS) & set(server.LAN_ENV_VARS)
        assert server.UI_REMOTE_OWNER_ENV in server._NOT_FROM_DOTENV

    def test_a_name_only_dotenv_can_have_set_is_removed(self):
        from pipeline.app import server
        env = {server.UI_REMOTE_OWNER_ENV: OWNER_LOGIN, "OTHER": "kept"}
        assert server._undo_dotenv(frozenset(), env) == [server.UI_REMOTE_OWNER_ENV]
        assert env == {"OTHER": "kept"}

    def test_a_name_the_environment_already_had_is_kept(self):
        from pipeline.app import server
        env = {server.UI_REMOTE_OWNER_ENV: OWNER_LOGIN}
        assert server._undo_dotenv(frozenset({server.UI_REMOTE_OWNER_ENV}), env) == []
        assert env == {server.UI_REMOTE_OWNER_ENV: OWNER_LOGIN}

    def test_nothing_added_is_nothing_removed(self):
        from pipeline.app import server
        env = {}
        assert server._undo_dotenv(frozenset(), env) == [] and env == {}

    def test_a_dotenv_owner_never_reaches_the_process(self, monkeypatch, capsys):
        """The import-time wiring, without touching the developer's real .env:
        a stand-in load_dotenv plays a .env that names an owner."""
        import os
        import dotenv
        from pipeline.app import server
        real = dotenv.load_dotenv

        def dotenv_naming_an_owner(*args, **kwargs):
            os.environ[server.UI_REMOTE_OWNER_ENV] = OWNER_LOGIN
            return True

        monkeypatch.delenv(server.UI_REMOTE_OWNER_ENV, raising=False)
        monkeypatch.setattr(dotenv, "load_dotenv", dotenv_naming_an_owner)
        try:
            importlib.reload(server)      # without the undo: SystemExit (no UI_LAN)
            assert server.UI_REMOTE_OWNER_ENV not in os.environ
            assert f"Ignored {server.UI_REMOTE_OWNER_ENV} from .env" in capsys.readouterr().out
        finally:
            monkeypatch.setattr(dotenv, "load_dotenv", real)
            monkeypatch.setenv(server.UI_REMOTE_OWNER_ENV, "")
            importlib.reload(server)


class TestLocalOnlyReads:
    """A read is open to whoever has the password, except the few whose answer
    exists for a control only the person at the machine is shown. Hiding the
    control hid nothing a URL could not fetch: a viewer on a hosted board read
    the hand-off prompt (with this server's paths), the wizard's prefill (the
    candidate's name, email and location), and ran `gh` on the server's
    credentials through the wizard's and the template check's probes."""

    @staticmethod
    def _no_gh(server, monkeypatch):
        """Nothing real runs if a read gets through: each stand-in fails as an
        unreachable gh would."""
        def offline(*a, **k):
            raise server.gh.GhError("offline")
        for name in ("current_repo", "repo_visibility", "list_secret_names", "list_variables"):
            monkeypatch.setattr(server.gh, name, offline)
        monkeypatch.setattr(server.self_update, "update_available", offline)

    @staticmethod
    def _urls(server):
        return [re.sub(r"\{[^}]*\}", "1", path) for path in sorted(server._LOCAL_ONLY_READS)]

    def test_a_lan_viewer_is_refused_each(self, lan, monkeypatch):
        self._no_gh(lan.module, monkeypatch)
        c = lan.peer(LAN_PEER)
        for url in self._urls(lan.module):
            r = c.get(url)
            assert r.status_code == 403, f"{url} -> {r.status_code}"
            assert "loopback-only" in r.json()["detail"], url

    def test_on_a_hosted_board_the_owner_reads_the_wizards(self, owner, monkeypatch):
        """The Setup wizard is the owner's on their board, and so is what it
        prefills; the hand-off prompt and the template check stay the
        machine's."""
        server = owner.module
        self._no_gh(server, monkeypatch)
        c = owner.client()
        for template in sorted(server._LOCAL_ONLY_READS):
            url = re.sub(r"\{[^}]*\}", "1", template)
            r = c.get(url)
            if template in server._OWNER_READS:
                assert r.status_code not in (401, 403), f"{url} -> {r.status_code}"
            else:
                assert r.status_code == 403, f"{url} -> {r.status_code}"
                assert r.json()["detail"] == "That isn't available on the hosted board.", url

    def test_the_wizards_reads_answer_the_owner(self, owner, monkeypatch):
        """Not just past the gate: each answers 200 with gh standing in."""
        server = owner.module
        monkeypatch.setattr(server.gh, "current_repo", lambda: "octo-cat/job-search")
        monkeypatch.setattr(server.gh, "repo_visibility", lambda: "PRIVATE")
        monkeypatch.setattr(server.gh, "list_variables", lambda: {})
        c = owner.client()
        # The wizard's: the kit's, prep's and an application's reads take a row or
        # a file, and the task poll a task (TestApplyKit, TestInterviewPrep,
        # tests/test_application_card.py).
        for url in sorted(server._OWNER_READS - server._KIT_READS - server._PREP_READS
                          - server._APPLICATION_READS - server._TASK_READS):
            assert c.get(url).status_code == 200, url

    @pytest.mark.parametrize("login", [None, "someone-else"], ids=["a-viewer", "another-login"])
    def test_on_a_hosted_board_anyone_else_is_refused_each(self, owner, monkeypatch, login):
        """Another sign-in is told the owner could, as for the owner's
        changes, rather than that the route does not exist."""
        server = owner.module
        self._no_gh(server, monkeypatch)
        c = owner.client(login=login)
        for url in self._urls(server):
            r = c.get(url)
            assert r.status_code == 403, f"{url} -> {r.status_code}"
            template = next(t for t in server._LOCAL_ONLY_READS
                            if re.sub(r"\{[^}]*\}", "1", t) == url)
            assert r.json()["detail"] == (
                ("Only this board's owner can do that, and this sign-in isn't theirs. If "
                 "it should be, ask whoever runs this server.")
                if template in server._OWNER_READS
                else "That isn't available on the hosted board."), url

    def test_a_templated_read_is_judged_by_its_template_in_the_refusal_too(self, owner):
        """The guard hands _peer_refusal the template it judged by, so a read
        with a path parameter gets the sentence its template earns."""
        server = owner.module
        assert server._peer_refusal("GET", "/api/handoff/role-prompt/7",
                                    "/api/handoff/role-prompt/{num}") == (
            "That isn't available on the hosted board.")
        for template in server._OWNER_READS:
            assert "owner" in server._peer_refusal("GET", template, template)

    def test_the_admin_and_a_local_page_still_get_them(self, lan, monkeypatch):
        server = lan.module
        self._no_gh(server, monkeypatch)
        monkeypatch.setenv(server.UI_TRUST_LOOPBACK_PEER_ENV, "1")
        admin = lan.peer(LOOPBACK_PEER)
        for url in self._urls(server):
            assert admin.get(url).status_code not in (401, 403), url
        monkeypatch.setenv(server.UI_LAN_ENV, "")                       # no LAN mode at all
        local = TestClient(server.app, base_url="http://localhost")
        for url in self._urls(server):
            assert local.get(url).status_code not in (401, 403), url

    @pytest.mark.parametrize("who", ["a-viewer", "another-login", "the-owner", "a-lan-viewer"])
    def test_the_search_config_is_the_machines(self, owner, monkeypatch, tmp_path, who):
        """The local search editor's seed is the person's search — its
        location and target roles — and the editor sits in the Run local
        panel, which only the person at the machine is shown. It was an open
        read while the wizard's prefill of the same location was refused."""
        server = owner.module
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "search.yml").write_text(
            "searches:\n  - name: Dallas, TX\n    location: Dallas, TX\n", encoding="utf-8")
        monkeypatch.setattr(server, "ROOT", tmp_path)
        assert "/api/local-search" in server._LOCAL_ONLY_READS
        assert "/api/local-search" not in server._OWNER_READS
        if who == "a-lan-viewer":
            monkeypatch.delenv(server.UI_REMOTE_OWNER_ENV)
            c = TestClient(server.app, client=LAN_PEER, headers=dict(owner.auth))
        else:
            c = owner.client(login={"a-viewer": None, "another-login": "someone-else",
                                    "the-owner": OWNER_LOGIN}[who])
        r = c.get("/api/local-search")
        assert r.status_code == 403, r.text
        assert "Dallas" not in r.text
        monkeypatch.setenv(server.UI_LAN_ENV, "")                       # the machine itself
        assert "Dallas" in TestClient(server.app, base_url="http://localhost").get("/api/local-search").json()["content"]

    @pytest.mark.parametrize("login", [OWNER_LOGIN, None], ids=["the-owner", "a-viewer"])
    def test_health_names_no_server_path_off_the_machine(self, owner, monkeypatch, login):
        """An open read, so it says the board is up to everyone with the
        password, but where career-ops lives is a path on this server's disk."""
        server = owner.module
        body = owner.client(login=login).get("/api/health").json()
        assert body["status"] == "ok" and "applications_md_exists" in body
        assert "career_ops" not in body
        assert str(server._career_ops()) not in json.dumps(body)
        monkeypatch.setenv(server.UI_LAN_ENV, "")                       # the machine itself
        assert TestClient(server.app, base_url="http://localhost").get("/api/health").json()["career_ops"] == str(
            server._career_ops())

    def test_the_board_itself_stays_open(self, owner):
        c = owner.client(login=None)
        for url in ("/", "/api/jobs", "/api/reports/001", "/api/capabilities",
                    "/api/recheck-liveness/status", "/api/run-local/status", "/api/health"):
            assert c.get(url).status_code == 200, url

    def test_the_set_names_registered_read_routes(self, client):
        from starlette.routing import Route
        from pipeline.app import server
        reads = {r.path for r in server.app.routes
                 if isinstance(r, Route) and "GET" in (r.methods or ())}
        assert server._LOCAL_ONLY_READS <= reads
        assert server._OWNER_READS <= server._LOCAL_ONLY_READS

    def test_every_read_route_is_classified_on_purpose(self, client):
        """Reads are open by default, so a new GET that returns a person's
        résumé, answers or prep would reach every password holder unless
        someone remembered. Each GET or HEAD route is in exactly one of the
        two sets, so a new one fails here until it is put in one."""
        from starlette.routing import Route
        from pipeline.app import server
        reads = {r.path for r in server.app.routes
                 if isinstance(r, Route) and set(r.methods or ()) & server._SAFE_METHODS}
        both = server._OPEN_READS & server._LOCAL_ONLY_READS
        assert not both, f"in both sets: {sorted(both)}"
        unclassified = reads - server._OPEN_READS - server._LOCAL_ONLY_READS
        assert not unclassified, f"classify these GET routes: {sorted(unclassified)}"
        stale = (server._OPEN_READS | server._LOCAL_ONLY_READS) - reads
        assert not stale, f"not GET routes: {sorted(stale)}"


class TestCapabilitiesMode:
    """/api/capabilities' `mode` tells the page which controls this caller
    cannot use. `hide` is derived from the gate's own predicate, so the page
    cannot offer what the gate refuses: a local page and the admin hide
    nothing, a LAN viewer keeps Push and Refresh, and the owner adds Add-Job,
    ⚙ Setup, ▶ Run now, the re-check, the apply kit and interview prep."""

    @staticmethod
    def _mode(c):
        r = c.get("/api/capabilities")
        assert r.status_code == 200, r.text
        return r.json()["mode"]

    def test_a_local_page_hides_nothing(self, client):
        assert self._mode(client) == {"kind": "local", "hide": [], "refused_fields": {}}

    def test_the_admin_hides_nothing(self, lan, monkeypatch):
        monkeypatch.setenv(lan.module.UI_TRUST_LOOPBACK_PEER_ENV, "1")
        assert self._mode(lan.peer(LOOPBACK_PEER)) == {"kind": "admin", "hide": [],
                                                      "refused_fields": {}}

    def test_a_lan_viewer_keeps_push_and_refresh(self, lan):
        mode = self._mode(lan.peer(LAN_PEER))
        assert mode["kind"] == "lan"
        assert set(mode["hide"]) == set(lan.module._CONTROL_ROUTES) - {"push-btn", "refresh-btn"}

    def test_the_owner_also_keeps_add_job_setup_run_recheck_the_kit_prep_and_applications(self, owner):
        mode = self._mode(owner.client())
        assert mode["kind"] == "owner"
        assert set(mode["hide"]) == (set(owner.module._CONTROL_ROUTES)
                                     - {"add-job-btn", "setup-link", "run-btn", "recheck-btn",
                                        "kit-btn", "prep-btn", "application-btn", "stop-btn",
                                        "answers-btn", "auto-btn", "ready-bar", "push-btn", "refresh-btn"})

    def test_the_owner_is_told_the_settings_they_cannot_set(self, owner):
        """The route refuses them (TestOwnerLocalConfig), so the page hides
        their controls: each field with its control's id on the wizard."""
        server = owner.module
        assert self._mode(owner.client())["refused_fields"] == {
            field: cid for field, (cid, _) in server._OWNER_REFUSED_FIELDS.items()}
        assert self._mode(owner.client(login="someone-else"))["refused_fields"] == {}

    def test_another_sign_in_on_an_owner_board_is_a_viewer(self, owner):
        mode = self._mode(owner.client(login="someone-else"))
        assert mode["kind"] == "lan" and "add-job-btn" in mode["hide"]

    def test_every_hidden_control_is_one_the_gate_refuses(self, lan, owner):
        server = owner.module
        for c in (lan.peer(LAN_PEER), owner.client()):
            for cid in self._mode(c)["hide"]:
                method, path = server._CONTROL_ROUTES[cid]
                assert c.request(method, path, json={}).status_code == 403, cid


class TestGateTables:
    """The tables the gate and the page read must name real things: a typo is
    a control nobody can hide, or an owner route that silently stays shut.
    That every control is an element on the page is
    tests/test_app_static_mode.py's to hold."""

    @staticmethod
    def _registered(server):
        from starlette.routing import Route
        return {(m, r.path) for r in server.app.routes if isinstance(r, Route)
                for m in (r.methods or ())}

    def test_every_listed_request_is_a_registered_fixed_path_route(self, client):
        from pipeline.app import server
        registered = self._registered(server)
        for method, path in [*server._CONTROL_ROUTES.values(), *server._OWNER_MUTABLE]:
            assert "{" not in path, f"{method} {path}: the gate compares exact paths"
            assert (method, path) in registered, f"{method} {path} is not a route"

    def test_owner_routes_are_posts(self):
        """Ids ride in the body; polling and downloads are GETs, which the gate
        peer-gates only to keep a few reads for the machine (_LOCAL_ONLY_READS),
        so nothing but a POST belongs in the owner's set."""
        from pipeline.app import server
        assert {m for m, _ in server._OWNER_MUTABLE} == {"POST"}

    def test_no_route_takes_a_read_method_and_a_mutating_one(self, client):
        """The gate lets GET and HEAD through to everything but a few reads
        (_LOCAL_ONLY_READS), which is sound only while neither reaches a
        handler that changes state."""
        from starlette.routing import Route
        from pipeline.app import server
        for r in server.app.routes:
            if isinstance(r, Route):
                methods = set(r.methods or ())
                assert not (methods & server._SAFE_METHODS and methods - server._SAFE_METHODS), r.path


class _InlineScriptFinder(HTMLParser):
    """Collects what the Content-Security-Policy would block: a <script>
    without src, an on*= handler, a javascript: URL."""

    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and not attrs.get("src"):
            self.found.append(f"<script> at line {self.getpos()[0]} has no src")
        for name, value in attrs.items():
            if name.startswith("on"):
                self.found.append(f"{name}= on <{tag}> at line {self.getpos()[0]}")
            if (value or "").strip().lower().startswith("javascript:"):
                self.found.append(f"javascript: URL on <{tag}> at line {self.getpos()[0]}")


class TestTheAccessLog:
    def test_it_names_no_company(self, client, caplog):
        """uvicorn's own server and formatter, since the names travel in the address."""
        import asyncio
        import logging

        import uvicorn
        from uvicorn.logging import AccessFormatter
        from pipeline.app import server

        async def ask():
            running = uvicorn.Server(uvicorn.Config(server.app, port=0, log_config=None, lifespan="off"))
            serving = asyncio.create_task(running.serve())
            while not running.started:
                await asyncio.sleep(0.01)
            port = running.servers[0].sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET /api/kit/1?company=Globex&role=Analyst HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            await reader.read()
            writer.close()
            running.should_exit = True
            await serving

        with caplog.at_level(logging.INFO, logger="uvicorn.access"):
            asyncio.run(asyncio.wait_for(ask(), 20))
        [record] = [r for r in caplog.records if r.name == "uvicorn.access"]
        line = AccessFormatter("%(client_addr)s %(request_line)s %(status_code)s", use_colors=False).format(record)
        assert "GET /api/kit/1 HTTP/1.1" in line and "Globex" not in line and "Analyst" not in line


class TestSecurityHeaders:
    """Reports are model-written from untrusted postings and inserted with
    innerHTML, so the page runs no script that is not a file of its own. Every
    response carries the policy — the gate's own refusals included, which is
    why the middleware is defined after the guard."""

    @staticmethod
    def _assert_headers(r):
        from pipeline.app import server
        for name, value in server._SECURITY_HEADERS.items():
            assert r.headers.get(name) == value, (r.status_code, name)

    def test_the_policy_allows_no_inline_script(self):
        from pipeline.app import server
        policy = dict(d.strip().split(" ", 1)
                      for d in server._SECURITY_HEADERS["Content-Security-Policy"].split(";"))
        assert policy["script-src"] == "'self'"
        assert policy["object-src"] == "'none'"
        assert policy["frame-ancestors"] == "'none'"
        assert server._SECURITY_HEADERS["X-Content-Type-Options"] == "nosniff"

    def test_a_normal_response(self, client):
        r = client.get("/api/health")
        assert r.status_code == 200
        self._assert_headers(r)

    def test_the_page_itself(self, client):
        r = client.get("/")
        assert r.status_code == 200 and "<html" in r.text.lower()
        self._assert_headers(r)

    def test_a_404(self, client):
        r = client.get("/api/reports/999")
        assert r.status_code == 404
        self._assert_headers(r)

    def test_the_localhost_guards_403(self, client):
        r = client.post("/api/status", json={"num": "1", "status": "Applied"},
                        headers={"Origin": "http://evil.example"})
        assert r.status_code == 403
        self._assert_headers(r)

    def test_the_lan_guards_401(self, lan):
        r = TestClient(lan.module.app, client=LAN_PEER).get("/api/jobs")
        assert r.status_code == 401
        self._assert_headers(r)

    def test_the_lan_guards_403(self, lan):
        r = lan.peer(LAN_PEER).post("/api/reset", json={})
        assert r.status_code == 403
        self._assert_headers(r)

    def test_a_500_from_a_route_that_raises(self, client, monkeypatch):
        """Starlette sends an uncaught exception's 500 from outside every app
        middleware, so the header middleware never sees it."""
        from pipeline.app import data, server

        def explode(*a, **k):
            raise RuntimeError("tracker exploded")
        monkeypatch.setattr(data, "load_jobs", explode)
        r = TestClient(server.app, base_url="http://localhost", raise_server_exceptions=False).get("/api/jobs")
        assert r.status_code == 500
        assert r.text == "Internal Server Error"     # nothing of the exception's own
        self._assert_headers(r)

    def test_the_pages_own_files_keep_the_type_nosniff_needs(self, client, monkeypatch):
        """A registry that maps .js to text/plain (some Windows machines do)
        would have the browser refuse app.js under nosniff; the server pins
        the two types its page loads, whatever the platform's table says."""
        import mimetypes
        from pipeline.app import server
        mimetypes.add_type("text/plain", ".js")       # what such a registry says
        mimetypes.add_type("text/plain", ".css")
        try:
            importlib.reload(server)
            c = TestClient(server.app, base_url="http://localhost")
            assert c.get("/app.js").headers["content-type"].startswith("text/javascript")
            assert c.get("/styles.css").headers["content-type"].startswith("text/css")
        finally:
            importlib.reload(server)

    def test_the_pages_carry_no_inline_script(self):
        from pipeline.app import server
        pages = sorted(server.STATIC_DIR.glob("*.html"))
        assert pages, "no pages scanned"
        for page in pages:
            finder = _InlineScriptFinder()
            finder.feed(page.read_text(encoding="utf-8"))
            assert not finder.found, f"{page.name}: {finder.found}"

    def test_the_scripts_build_no_inline_script(self):
        """The HTML app.js and onboard.js build from strings: no <script>, no
        on*= attribute inside a tag, no javascript: URL. A text check, since
        there is no JS harness; event handlers belong in addEventListener."""
        from pipeline.app import server
        scripts = sorted(server.STATIC_DIR.glob("*.js"))
        assert scripts, "no scripts scanned"
        handler_in_a_tag = re.compile(r"<[a-zA-Z][\w-]*\b[^<>]*?\son[a-z]+\s*=")
        for script in scripts:
            text = script.read_text(encoding="utf-8")
            assert "<script" not in text.lower(), script.name
            assert "javascript:" not in text.lower(), script.name
            m = handler_in_a_tag.search(text)
            assert not m, f"{script.name}: {m.group(0)!r}"


def _ready_to_evaluate(server, monkeypatch, *, hosted=False):
    """Make features.report say Add-Job can run: a provider key whose SDK is
    there, and a CV on disk; hosted, also node, merge-tracker.mjs and
    career-ops' node_modules. Nothing real is called — the provider caller,
    the fetch and the merge are each test's own stand-ins."""
    from pipeline import batch_evaluate
    from pipeline.app import features
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(batch_evaluate, "provider_sdk_missing", lambda provider: None)
    co = server._career_ops_local()
    (co / "cv.md").write_text("# Pat Doe\n\nAnalyst.", encoding="utf-8")
    if hosted:
        (co / "merge-tracker.mjs").write_text("// stand-in", encoding="utf-8")
        (co / "node_modules").mkdir(exist_ok=True)
        monkeypatch.setattr(features.shutil, "which",
                            lambda name, *a, **k: "/usr/bin/node" if name == "node" else None)
    return co


class TestAddJobIncompleteEvaluation:
    """#204: an answer that is not a whole evaluation is a failure on both
    Add-Job routes, and writes nothing. It used to come back as
    {"ok": true, "score": null} for a role that would never reach the tracker."""

    # The prompt's one sanctioned tagless answer: the model's own failure.
    TAGLESS = ('<evaluation><summary>{"status": "failed", "error": "the posting '
               'page was empty"}</summary></evaluation>')
    BODY = {"url": "https://x.example/jobs/7", "company": "Initech", "role": "Analyst"}

    @pytest.fixture
    def evaluating(self, client, monkeypatch):
        from pipeline.app import server
        # The pre-flight now reads readiness from features before anything is
        # spent, so the provider key and the CV have to be really there.
        _ready_to_evaluate(server, monkeypatch)
        monkeypatch.setattr(server, "_detect_provider", lambda: "anthropic")
        monkeypatch.setattr(server, "_fetch_jd", lambda url, **kw: "JD text")
        monkeypatch.setattr(server, "_load_eval_system_prompt", lambda **kw: "SYSTEM")
        monkeypatch.setattr(server, "_build_caller", lambda provider, model, **_: None)
        monkeypatch.setattr(server, "_call_with_retry", lambda caller, system, user: self.TAGLESS)
        merges = []
        monkeypatch.setattr(server, "run_merge_tracker", lambda co: merges.append(co) or True)
        co = server._career_ops_local()
        written = lambda: (sorted(p.name for p in (co / "reports").glob("*")),
                           sorted(p.name for p in (co / "batch" / "tracker-additions").glob("*")))
        return server, written, merges

    def test_the_sync_route_is_a_502_and_writes_nothing(self, client, evaluating):
        _, written, merges = evaluating
        r = client.post("/api/jobs/add", json=self.BODY)
        assert r.status_code == 502
        assert r.json()["detail"] == ("LLM evaluation was incomplete: the model reported "
                                      "a failed evaluation (26-char reason withheld)")
        assert written() == (["001-acme.md"], [])      # only the fixture's own report
        assert merges == []

    def test_the_background_route_reports_why(self, client, evaluating):
        server, written, merges = evaluating
        server._run_add_job("t-204", self.BODY["url"], "Initech", "Analyst")
        r = client.get("/api/jobs/add-status/t-204")
        assert r.json() == {"status": "error", "error": "the model reported a failed "
                                                        "evaluation (26-char reason withheld)"}
        assert written() == (["001-acme.md"], [])
        assert merges == []


ADD_JOB_ANSWER = ("<evaluation><report># Globex — Dev\n\nA fair match.</report>"
                  "<tracker_tsv>2\t2026-12-05\tGlobex\tDev\tEvaluated\t4.0/5\t\t"
                  "[002](reports/002-globex-2026-12-05.md)\t</tracker_tsv>"
                  '<summary>{"score": 4.0, "company": "Globex", "role": "Dev"}</summary>'
                  "</evaluation>")
# A page with an apply control and a description long enough to be one.
READABLE_PAGE = ("<html><body><div id=\"jobDescriptionText\">"
                 + "Analyse claims data and report on trends. " * 20
                 + "</div><button>Apply now</button></body></html>")
# One LinkedIn job, linked as a job-alert email links it and as a search page's
# address bar carries it, and the guest endpoint both are read through.
LINKEDIN_ALERT_LINK = ("https://www.linkedin.com/comm/jobs/view/4419521927/"
                       "?trackingId=abc%3D%3D&refId=xyz&midToken=AQ")
LINKEDIN_SEARCH_LINK = ("https://www.linkedin.com/jobs/search/?currentJobId=4419521927"
                        "&keywords=registered%20nurse&location=Dallas")
LINKEDIN_GUEST_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4419521927"
# A company's job board, which is where an error redirect from a closed posting
# lands: well past the floor, and none of it the posting's description.
LISTING_PAGE = ("<html><body><h1>Careers at Acme</h1>"
                + "".join(f"<a href=\"/jobs/{i}\">Role number {i} — Dallas, TX</a> "
                          for i in range(30))
                + "</body></html>")
# A paste long enough to be a description (a hosted owner's floor is the fetch's).
PASTED_JD = "Pasted: coordinate patient intake and registration for the clinic. " * 6
# ADD_JOB_ANSWER's row as merge-tracker would land it.
ADD_JOB_ROW = ("| 2 | 2026-12-05 | Globex | Dev | 4.0/5 | Evaluated | ❌ "
               "| [002](reports/002-globex-2026-12-05.md) | |\n")


def _put_on_board(co, url):
    """Give the client fixture's one row (#001, Acme — Eng) `url` as its
    posting, in Notes, where data.extract_url reads it."""
    apps = co / "data" / "applications.md"
    apps.write_text(apps.read_text(encoding="utf-8").replace(
        "| APPLY |", f"| APPLY — {url} |"), encoding="utf-8")


def _wait_for_add_job(c, job_id, timeout=10.0):
    """Poll a background Add-Job to its end, as the page does."""
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = c.get(f"/api/jobs/add-status/{job_id}")
        assert r.status_code == 200, r.text
        if r.json()["status"] != "pending":
            return r.json()
        time.sleep(0.01)
    raise AssertionError(f"Add-Job {job_id} never finished")


@pytest.fixture
def adding(client, monkeypatch):
    """A local copy ready to evaluate, with the posting fetch, the provider
    call and the merge stood in. `h.fetch` is what the fetch returns (or an
    exception it raises), `h.answer` what the model answers (or raises),
    `h.merged` what the merge reports; every fetch and call is recorded.
    A test waits for every evaluation it starts (`h.run`): a worker that
    outlived the test would meet the real fetch and provider."""
    import threading
    from types import SimpleNamespace
    from pipeline.app import server
    co = _ready_to_evaluate(server, monkeypatch)
    h = SimpleNamespace(server=server, co=co, client=client, fetches=[], calls=[],
                        fetch=("active", "apply control visible", READABLE_PAGE),
                        answer=ADD_JOB_ANSWER, merged=True, gate=None)

    def fetch(url, timeout=8, *, public_only=False):
        h.fetches.append((url, public_only))
        if isinstance(h.fetch, BaseException):
            raise h.fetch
        return h.fetch

    def call(caller, system, user):
        h.calls.append(user)
        if h.gate is not None:
            assert h.gate.wait(10), "the test never opened the gate"
        if isinstance(h.answer, BaseException):
            raise h.answer
        return h.answer

    monkeypatch.setattr(server, "fetch_and_classify", fetch)
    monkeypatch.setattr(server, "_build_caller", lambda provider, model, **_: None)
    monkeypatch.setattr(server, "_call_with_retry", call)
    monkeypatch.setattr(server, "run_merge_tracker", lambda co: h.merged)
    monkeypatch.setattr(server.gh, "latest_successful_run", lambda *a, **k: None)
    h.Event = threading.Event

    def start(c=None, **body):
        r = (c or client).post("/api/jobs/add-async",
                               json={"url": "https://jobs.example.com/7", **body})
        return r

    def run(c=None, **body):
        r = start(c, **body)
        assert r.status_code == 200, r.text
        return _wait_for_add_job(c or client, r.json()["job_id"])

    h.start, h.run = start, run
    return h


class TestAddJobOneAtATime:
    """Tracker and report numbers are minted with no lock, and a Refresh or a
    Push replaces the tracker between an evaluation's mint and its merge, so
    one evaluation runs at a time and none runs beside a sync: each refuses the
    other with a sentence rather than queueing."""

    def test_a_second_evaluation_while_one_is_in_flight_is_refused(self, adding):
        adding.gate = adding.Event()
        first = adding.start()
        assert first.status_code == 200, first.text
        try:
            second = adding.start(url="https://jobs.example.com/8")
            assert second.status_code == 409
            assert second.json()["detail"] == ("Another job is still being evaluated — "
                                               "wait for it to finish.")
        finally:
            adding.gate.set()
        assert _wait_for_add_job(adding.client, first.json()["job_id"])["status"] == "done"
        assert adding.run(url="https://jobs.example.com/8")["status"] == "done"

    def test_refresh_and_push_are_refused_while_one_is_in_flight(self, adding):
        adding.gate = adding.Event()
        first = adding.start()
        try:
            for path in ("/api/refresh", "/api/push-status"):
                r = adding.client.post(path)
                assert r.status_code == 409, path
                assert r.json()["detail"] == ("A job is still being evaluated — wait for it "
                                              "to finish, then try again."), path
        finally:
            adding.gate.set()
        _wait_for_add_job(adding.client, first.json()["job_id"])
        # Free again: no cloud run to pull (404), nothing pending to push (400).
        assert adding.client.post("/api/refresh").status_code == 404
        assert adding.client.post("/api/push-status").status_code == 400

    def test_a_crashed_evaluation_frees_the_board(self, adding, monkeypatch):
        def explode(provider, model, **_):
            raise RuntimeError("caller would not build")
        monkeypatch.setattr(adding.server, "_build_caller", explode)
        done = adding.run()
        assert done == {"status": "error", "error": "caller would not build"}
        assert adding.client.post("/api/refresh").status_code == 404
        assert adding.run()["status"] == "error"        # accepted, so the slot was free

    def test_an_evaluation_asked_for_during_a_sync_is_refused(self, adding):
        with adding.server._no_add_job_in_flight():
            r = adding.start()
        assert r.status_code == 409
        assert r.json()["detail"] == ("The board is syncing with the cloud right now — "
                                      "try again in a minute.")
        assert adding.calls == [] and adding.server._add_job_tasks == {}

    def test_the_sync_route_takes_the_same_slot(self, adding):
        adding.server._claim_add_job("someone-else")
        try:
            r = adding.client.post("/api/jobs/add", json={"url": "https://jobs.example.com/7"})
            assert r.status_code == 409
        finally:
            adding.server._release_add_job("someone-else")
        assert adding.calls == []

    def test_a_local_run_is_refused_while_one_is_in_flight(self, adding, monkeypatch):
        """Both mint report and tracker numbers from disk, and the evaluation
        in flight has minted its own before its report exists to be counted."""
        started = []
        monkeypatch.setattr(adding.server.local_run, "start",
                            lambda opts: started.append(opts) or {"running": True})
        adding.server._claim_add_job("someone-else")
        try:
            r = adding.client.post("/api/run-local", json={})
            assert r.status_code == 409
            assert r.json()["detail"] == ("A job is still being evaluated — wait for it "
                                          "to finish, then try again.")
        finally:
            adding.server._release_add_job("someone-else")
        assert started == []
        assert adding.client.post("/api/run-local", json={}).status_code == 200
        assert len(started) == 1

    def test_a_local_run_started_after_the_preflight_is_seen_by_the_claim(self, adding,
                                                                          monkeypatch):
        """The pre-flight asks about a local run before its readiness and
        duplicate checks, so a run started in that window was missed and both
        minted numbers from disk; the claim asks again under the slot's lock."""
        asked = []

        def is_running():
            asked.append(1)
            return len(asked) > 1          # not running at the pre-flight, then running
        monkeypatch.setattr(adding.server.local_run, "is_running", is_running)
        r = adding.start()
        assert r.status_code == 409, r.text
        assert r.json()["detail"].startswith("A local pipeline run is in progress.")
        assert adding.server._add_job_running is None
        assert adding.server._add_job_tasks == {} and adding.fetches == []

    def test_an_add_job_claimed_while_a_local_run_starts_is_refused(self, adding,
                                                                    monkeypatch):
        """run_local checks the slot and starts the run under the slot's lock,
        so a claim arriving mid-start waits for it and then sees the run."""
        import threading
        from fastapi import HTTPException
        server = adding.server
        running, racers, outcome = [], [], {}
        monkeypatch.setattr(server.local_run, "is_running", lambda: bool(running))

        def claim():
            try:
                server._claim_add_job("racer")
                outcome["claim"] = "claimed"
            except HTTPException as exc:
                outcome["claim"] = exc.status_code

        def start(opts):
            racer = threading.Thread(target=claim)
            racers.append(racer)
            racer.start()
            racer.join(0.3)                # the claim lands while the run is starting
            running.append(opts)
            return {"running": True}
        monkeypatch.setattr(server.local_run, "start", start)
        try:
            assert adding.client.post("/api/run-local", json={}).status_code == 200
            racers[0].join(5)
        finally:
            server._release_add_job("racer")
        assert outcome == {"claim": 409}


@pytest.fixture
def dripping():
    """A local page that never finishes: it answers at once, then sends one
    byte every 0.2 s for as long as the test runs, which keeps every read
    inside requests' per-read timeout. Stopped at teardown, which also ends
    the fetch thread a deadline abandoned."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    stop = threading.Event()

    class Drip(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "1000000")
            self.end_headers()
            while not stop.is_set():
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                except OSError:
                    return
                stop.wait(0.2)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Drip)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/jobs/7"
    finally:
        stop.set()
        httpd.shutdown()
        httpd.server_close()


class TestAddJobFetchDeadline:
    """requests' timeout bounds each read, not the fetch, so a page that sends
    a byte every few seconds kept the evaluation — and with it the board's one
    slot, which Refresh and Push wait on — for as long as the far end liked.
    The fetch now has a deadline of its own."""

    def test_a_page_that_never_finishes_frees_the_board(self, adding, dripping,
                                                        monkeypatch):
        import time
        pytest.importorskip("requests")
        from pipeline import screen
        server = adding.server
        monkeypatch.setattr(server, "fetch_and_classify", screen.fetch_and_classify)
        monkeypatch.setattr(server, "_JD_FETCH_DEADLINE", 0.5)
        began = time.monotonic()
        done = adding.run(url=dripping)
        assert time.monotonic() - began < 8, "the deadline did not end the fetch"
        assert done["status"] == "done", done        # locally, evaluated with a note
        assert "the page took more than 0.5 s to load" in done["result"]["jd_note"]
        # The page is still dripping, and the board is free.
        assert adding.client.post("/api/refresh").status_code == 404
        assert server._add_job_running is None

    def test_a_fetch_inside_the_deadline_is_answered_as_before(self, adding):
        assert adding.server._fetch_jd("https://jobs.example.com/7", deadline=5) \
            .startswith("Analyse claims data")

    def test_a_fetch_that_raises_inside_the_deadline_still_says_why(self, adding):
        adding.fetch = ImportError("No module named 'requests'")
        with pytest.raises(adding.server._JdUnreadable) as caught:
            adding.server._fetch_jd("https://jobs.example.com/7", deadline=5)
        assert caught.value.why == "the requests package isn't installed"


class TestAddJobLocal:
    """A local copy keeps the behaviour it always had: it evaluates whatever
    the fetch returned and reports a failed merge afterwards. What changed is
    that each of those is now SAID, and that the pre-flight refuses before the
    worker starts rather than from inside it."""

    def test_a_readable_page_is_evaluated(self, adding):
        done = adding.run(company="Globex", role="Dev")
        assert done["status"] == "done"
        result = done["result"]
        assert result["merged"] is True and result["score"] == 4.0
        assert "merge_note" not in result and "jd_note" not in result
        assert adding.fetches == [("https://jobs.example.com/7", False)]
        assert "Analyse claims data" in adding.calls[0]

    def test_a_pasted_description_skips_the_fetch(self, adding):
        done = adding.run(jd_text="  Pasted: coordinate patient intake.  ")
        assert done["status"] == "done"
        assert adding.fetches == []
        assert "Pasted: coordinate patient intake." in adding.calls[0]
        assert "jd_note" not in done["result"]

    def test_a_pasted_description_is_capped_where_a_fetched_one_is(self, adding):
        from pipeline.screen import _MAX_DESCRIPTION_CHARS
        adding.run(jd_text="x" * (_MAX_DESCRIPTION_CHARS + 500))
        assert "x" * _MAX_DESCRIPTION_CHARS in adding.calls[0]
        assert "x" * (_MAX_DESCRIPTION_CHARS + 1) not in adding.calls[0]

    @pytest.mark.parametrize("fetch, why", [
        (("uncertain", "request error: timed out", ""), "request error: timed out"),
        (("throttled", "HTTP 429 (rate-limited / sign-in wall)", "<html></html>"), "HTTP 429"),
        (("expired", "HTTP 404", "<body>gone</body>"), "HTTP 404"),
        (("active", "apply control visible", "<body>Apply now</body>"), "almost no text"),
        (ImportError("No module named 'requests'"), "requests package isn't installed"),
    ], ids=["empty", "throttled", "expired", "too-short", "no-requests"])
    def test_an_unreadable_page_is_still_evaluated_with_a_note(self, adding, fetch, why):
        adding.fetch = fetch
        done = adding.run()
        assert done["status"] == "done", done
        assert len(adding.calls) == 1
        note = done["result"]["jd_note"]
        assert note.startswith("Couldn't read the job description (") and why in note

    def test_a_closed_posting_read_in_full_says_it_is_closed(self, adding):
        """A closed LinkedIn posting keeps its whole JD under the banner, so
        the description WAS read: telling the person it was not, and to pay
        for the same evaluation again, is wrong twice."""
        adding.fetch = ("expired", "body: no longer accepting applications", READABLE_PAGE)
        done = adding.run()
        assert done["status"] == "done", done
        assert done["result"]["jd_note"] == ("This posting looks closed (the page says "
                                             "it's no longer open) — check it's still open "
                                             "before you apply.")
        assert "Analyse claims data" in adding.calls[0]

    def test_a_closed_page_with_no_description_never_quotes_the_pattern(self, adding):
        adding.fetch = ("expired", "body: job(?:(?!job).)*?no longer open",
                        "<body>gone</body>")
        note = adding.run()["result"]["jd_note"]
        assert note.startswith("Couldn't read the job description (the posting looks "
                               "closed: the page says it's no longer open)"), note
        assert "body:" not in note and "(?" not in note

    @pytest.mark.parametrize("reason, said", [
        ("error redirect: https://boards.greenhouse.io/acme?error=true",
         "the site sends that link to an error page"),
        ("HTTP 404", "HTTP 404"),
        (r"listing page: \d+ jobs found", "the link now opens a list of jobs instead"),
    ], ids=["error-redirect", "http-404", "listing-page"])
    def test_a_closure_read_off_another_page_says_the_description_was_not_read(
            self, adding, reason, said):
        """Only a closure banner sits on the posting's own page. An error
        redirect lands on the company's job board, a 404 on its error page,
        and their text — long enough to pass the floor — is never the
        description, so the score is still one that may be off."""
        from pipeline.screen import extract_description
        adding.fetch = ("expired", reason, LISTING_PAGE)
        assert len(extract_description(LISTING_PAGE)) >= adding.server._MIN_CONTENT_CHARS
        note = adding.run()["result"]["jd_note"]
        assert note == (f"Couldn't read the job description (the posting looks closed: "
                        f"{said}), so the score may be off — paste the description and "
                        "evaluate again for a better one.")

    def test_the_addition_is_dated_as_the_cloud_would_date_it(self, adding, monkeypatch):
        """Not by this machine's clock alone, which in the evening is a day
        behind the cloud's (`evaluation_day`)."""
        monkeypatch.setattr(adding.server, "evaluation_day", lambda: "2031-02-03")
        num = adding.run()["result"]["tracker_num"]
        written = (adding.co / "batch" / "tracker-additions" / f"manual-{num}.tsv").read_text(
            encoding="utf-8")
        assert "\t2031-02-03\t" in written
        assert "**Evaluation Date:** 2031-02-03" in adding.calls[0]

    def test_a_merge_that_took_the_file_but_not_the_evaluation_says_so(self, adding, monkeypatch):
        """Nothing is queued any more, so no later merge adds it."""
        def merge(co):
            for f in (co / "batch" / "tracker-additions").glob("*.tsv"):
                f.unlink()
            return False
        monkeypatch.setattr(adding.server, "run_merge_tracker", merge)
        assert adding.run()["result"]["merge_note"] == (
            "The report was written, but the board did not take this evaluation. The terminal "
            "running the UI says why and what to do.")

    def test_an_unclean_merge_says_where_the_role_waits(self, adding):
        adding.merged = False
        result = adding.run()["result"]
        assert result["merged"] is False
        assert "career-ops/batch/tracker-additions" in result["merge_note"]
        assert "next merge" in result["merge_note"]

    def test_an_unclean_merge_that_landed_the_role_says_so(self, adding, monkeypatch):
        """run_merge_tracker's False also covers a merge that landed this role
        while something older in the queue was refused (#240)."""
        apps = adding.co / "data" / "applications.md"

        def merge(co):
            apps.write_text(apps.read_text(encoding="utf-8") + ADD_JOB_ROW, encoding="utf-8")
            return False
        monkeypatch.setattr(adding.server, "run_merge_tracker", merge)
        result = adding.run()["result"]
        assert result["merged"] is False
        assert result["merge_note"] == ("It was added, but another addition in "
                                        "career-ops/batch/tracker-additions could not be "
                                        "merged — the terminal running the UI says why.")

    def test_the_sync_route_answers_with_merged(self, adding):
        r = adding.client.post("/api/jobs/add", json={"url": "https://jobs.example.com/7"})
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True and r.json()["merged"] is True
        assert r.json()["provider"] == "anthropic"

    def test_a_provider_failure_keeps_its_own_text(self, adding):
        adding.answer = RuntimeError("Error code: 529 overloaded")
        assert adding.run() == {"status": "error", "error": "Error code: 529 overloaded"}
        r = adding.client.post("/api/jobs/add", json={"url": "https://jobs.example.com/7"})
        assert r.status_code == 502
        assert r.json()["detail"] == "LLM evaluation failed: Error code: 529 overloaded"

    def test_a_missing_profile_is_refused_before_anything_starts(self, adding):
        (adding.co / "cv.md").unlink()
        r = adding.start()
        assert r.status_code == 409
        assert r.json()["detail"] == ("cv.md and profile.yml not found in career-ops. "
                                      "Complete the Setup wizard first.")
        assert adding.server._add_job_tasks == {} and adding.fetches == []

    def test_no_provider_is_refused_with_todays_text(self, adding, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY")
        r = adding.start()
        assert r.status_code == 503
        assert r.json()["detail"].startswith("No LLM provider configured. Use ⚙ Setup")

    def test_a_provider_with_no_sdk_is_refused(self, adding, monkeypatch):
        from pipeline import batch_evaluate
        monkeypatch.setattr(batch_evaluate, "provider_sdk_missing", lambda p: "anthropic")
        r = adding.start()
        assert r.status_code == 503
        assert "anthropic" in r.json()["detail"] and adding.server._add_job_tasks == {}

    def test_a_merge_that_cannot_run_does_not_refuse_locally(self, adding, monkeypatch):
        """The client fixture's career-ops has no merge-tracker.mjs and no
        node_modules: locally that has always been a report afterwards."""
        from pipeline.app import features
        monkeypatch.setattr(features.shutil, "which", lambda *a, **k: None)
        assert adding.run()["status"] == "done"


class TestAddJobTaskRegistry:
    def test_finished_tasks_are_bounded(self, client):
        from pipeline.app import server
        for i in range(server._ADD_JOB_TASKS_KEPT + 5):
            server._set_add_job_task(f"t{i}", {"status": "done", "result": {}})
        assert len(server._add_job_tasks) == server._ADD_JOB_TASKS_KEPT
        assert client.get("/api/jobs/add-status/t0").status_code == 404
        last = server._ADD_JOB_TASKS_KEPT + 4
        assert client.get(f"/api/jobs/add-status/t{last}").status_code == 200

    def test_a_pending_task_is_never_evicted(self, client):
        from pipeline.app import server
        server._set_add_job_task("running", {"status": "pending"})
        for i in range(server._ADD_JOB_TASKS_KEPT + 5):
            server._set_add_job_task(f"t{i}", {"status": "error", "error": "x"})
        assert client.get("/api/jobs/add-status/running").json() == {"status": "pending"}

    def test_an_unknown_id_is_404(self, client):
        assert client.get("/api/jobs/add-status/never-was").status_code == 404


class TestAddJobOwner:
    """A remote owner's Add-Job: the hosted board's own checks, and a sentence
    for everything the person can see. Nothing is evaluated blind, and nothing
    is spent on an evaluation that could never reach the board."""

    @pytest.fixture
    def hosted(self, owner, adding, monkeypatch):
        server = owner.module
        _ready_to_evaluate(server, monkeypatch, hosted=True)
        # The owner fixture says no provider is configured; this board has one.
        monkeypatch.setattr(server, "_detect_provider", lambda *a, **k: "anthropic")
        checked = []
        monkeypatch.setattr(server.net_guard, "check_url", checked.append)
        adding.checked = checked
        adding.c = owner.client()
        return adding

    def test_a_readable_page_is_fetched_through_the_guard(self, hosted):
        done = hosted.run(hosted.c)
        assert done["status"] == "done", done
        assert hosted.checked == ["https://jobs.example.com/7"]
        assert hosted.fetches == [("https://jobs.example.com/7", True)]

    def test_a_private_address_is_refused_in_the_request(self, hosted, monkeypatch):
        from pipeline import net_guard
        # The real check: a literal address resolves without a DNS lookup.
        monkeypatch.setattr(net_guard, "check_url", REAL_CHECK_URL)
        r = hosted.start(hosted.c, url="http://192.168.1.5/jobs/1")
        assert r.status_code == 400
        assert r.json()["detail"] == net_guard.R_INTERNAL
        assert hosted.fetches == [] and hosted.calls == []

    @pytest.mark.parametrize("missing", ["node", "checkout", "deps"])
    def test_a_merge_that_cannot_run_is_refused_before_any_spend(self, hosted, monkeypatch,
                                                                 missing):
        from pipeline.app import features
        if missing == "node":
            monkeypatch.setattr(features.shutil, "which", lambda *a, **k: None)
        elif missing == "checkout":
            (hosted.co / "merge-tracker.mjs").unlink()
        else:
            (hosted.co / "node_modules").rmdir()
        r = hosted.start(hosted.c)
        assert r.status_code == 503
        detail = r.json()["detail"]
        assert detail.startswith("This server can't add jobs to your board yet (")
        assert detail.endswith("Ask whoever runs this server.")
        assert hosted.fetches == [] and hosted.calls == []

    def test_a_missing_profile_points_at_setup(self, hosted):
        (hosted.co / "cv.md").unlink()
        r = hosted.start(hosted.c)
        assert r.status_code == 409
        assert r.json()["detail"] == ("Your profile isn't on this board yet. Finish ⚙ Setup "
                                      "to add it.")

    def test_a_job_already_on_the_board_is_refused(self, hosted):
        _put_on_board(hosted.co, "https://www.linkedin.com/jobs/view/4419521927/")
        r = hosted.start(hosted.c, url="https://www.linkedin.com/jobs/view/"
                                       "data-analyst-at-acme-4419521927?trk=public")
        assert r.status_code == 409
        assert r.json()["detail"] == "That job is already on your board (#001, Acme — Eng)."
        assert hosted.fetches == []
        other = hosted.run(hosted.c, url="https://www.linkedin.com/jobs/view/4419521928")
        assert other["status"] == "done", other

    @pytest.mark.parametrize("on_board, asked", [
        ("https://www.indeed.com/viewjob?jk=abc123def4567890",
         "https://www.indeed.com/rc/clk?jk=abc123def4567890&from=vj"),
        ("https://careers.example.com/jobs/42", "https://CAREERS.Example.com/jobs/42/#apply"),
        ("https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid=25679&siteid=5313"
         "#jobDetails=1474445_5313",
         "https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid=25679&siteid=5313"
         "#jobDetails=1474445_5313"),
        ("https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid=25679&siteid=5313"
         "#jobDetails=1474445_5313",
         "https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid=25679&siteid=5313"
         "#jobDetails=1474445_5313:~:text=Registered%20Nurse"),
        ("https://careers.example.com/jobs/42",
         "https://careers.example.com/jobs/42#:~:text=Registered%20Nurse"),
        ("https://www.linkedin.com/jobs/view/4419521927/", LINKEDIN_ALERT_LINK),
        ("https://www.linkedin.com/jobs/view/4419521927/", LINKEDIN_SEARCH_LINK),
        ("https://www.linkedin.com/jobs/view/4419521927/",
         "https://www.linkedin.com/jobs/collections/recommended/?currentJobId=4419521927"),
        (LINKEDIN_ALERT_LINK, "https://www.linkedin.com/jobs/view/4419521927"),
        ("https://www.indeed.com/viewjob?jk=abc123def4567890",
         "https://www.indeed.com/jobs?q=nurse&l=Dallas%2C+TX&vjk=abc123def4567890"),
    ], ids=["indeed-tracking-link", "host-case-slash-anchor", "same-fragment-route",
            "fragment-route-highlighted", "highlighted", "linkedin-alert-email",
            "linkedin-search-page", "linkedin-collection", "added-from-an-alert-email",
            "indeed-search-page"])
    def test_the_same_posting_spelled_another_way_is_refused(self, hosted, on_board, asked):
        _put_on_board(hosted.co, on_board)
        r = hosted.start(hosted.c, url=asked)
        assert r.status_code == 409, r.text
        assert r.json()["detail"] == "That job is already on your board (#001, Acme — Eng)."
        assert hosted.calls == []

    @pytest.mark.parametrize("on_board, asked", [
        ("https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid=25679&siteid=5313"
         "#jobDetails=1474445_5313",
         "https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid=25679&siteid=5313"
         "#jobDetails=1499999_5313"),
        ("https://jobs.acmestaffing.com/#/jobs/12345", "https://jobs.acmestaffing.com/#/jobs/67890"),
    ], ids=["brassring", "bullhorn"])
    def test_two_jobs_a_fragment_routed_site_tells_apart_are_not_one(self, hosted,
                                                                     on_board, asked):
        """Those sites keep the job id only in the fragment, so a key that
        dropped it refused every later job there, with no spelling to get past."""
        _put_on_board(hosted.co, on_board)
        done = hosted.run(hosted.c, url=asked, jd_text=PASTED_JD)
        assert done["status"] == "done", done

    @pytest.mark.parametrize("asked", [
        LINKEDIN_ALERT_LINK, LINKEDIN_SEARCH_LINK,
    ], ids=["alert-email", "search-page"])
    def test_a_linkedin_job_however_linked_is_read_through_the_guest_endpoint(self, hosted,
                                                                               asked):
        """Fetched as pasted, both read LinkedIn's sign-in page, which is long
        enough to pass the floor, so the job was scored on a login wall."""
        done = hosted.run(hosted.c, url=asked)
        assert done["status"] == "done", done
        assert hosted.fetches == [(LINKEDIN_GUEST_URL, True)]

    def test_a_pasted_description_skips_the_fetch(self, hosted):
        done = hosted.run(hosted.c, jd_text=PASTED_JD)
        assert done["status"] == "done" and hosted.fetches == []
        assert hosted.checked == ["https://jobs.example.com/7"]   # still the row's link

    @pytest.mark.parametrize("paste, detail", [
        ("https://www.linkedin.com/jobs/view/4419521927",
         "That's a link, not the job description — paste the posting's full text."),
        ("https://www.linkedin.com/jobs/view/4419521927/?" + "&".join(
            f"trk{i}=public_jobs_topcard_title" for i in range(20)),
         "That's a link, not the job description — paste the posting's full text."),
        ("Analyst role at Globex, hybrid.",
         "That's too short to be the job description — paste the posting's full text."),
    ], ids=["the-link", "a-link-past-the-floor", "a-few-words"])
    def test_a_paste_that_cannot_be_a_description_is_refused(self, hosted, paste, detail):
        """The fetch's floor, held to a paste: an owner is never evaluated blind,
        and the likeliest wrong paste is the link again."""
        r = hosted.start(hosted.c, jd_text=paste)
        assert r.status_code == 400
        assert r.json()["detail"] == detail
        assert hosted.calls == [] and hosted.server._add_job_tasks == {}

    @pytest.mark.parametrize("paste", ["", "Analyst role at Globex, hybrid.",
                                       "https://www.linkedin.com/jobs/view/4419521927"],
                             ids=["no-paste-and-no-links", "a-few-words", "the-link"])
    def test_a_job_on_the_board_is_said_so_before_anything_about_the_paste(
            self, hosted, monkeypatch, paste):
        """The answer does not depend on the paste: told to paste the full
        text first, the owner did, and was then told the job was there."""
        from pipeline.app import features
        monkeypatch.setattr(features, "_importable", lambda module: module != "requests")
        _put_on_board(hosted.co, "https://www.linkedin.com/jobs/view/4419521927/")
        r = hosted.start(hosted.c, url="https://www.linkedin.com/jobs/view/4419521927",
                         jd_text=paste)
        assert r.status_code == 409, r.text
        assert r.json()["detail"] == "That job is already on your board (#001, Acme — Eng)."

    def test_without_requests_a_link_alone_is_refused(self, hosted, monkeypatch):
        from pipeline.app import features
        monkeypatch.setattr(features, "_importable", lambda module: module != "requests")
        r = hosted.start(hosted.c)
        assert r.status_code == 400
        assert r.json()["detail"] == features.NO_LINKS
        assert hosted.run(hosted.c, jd_text=PASTED_JD)["status"] == "done"

    def test_a_page_too_slow_to_read_is_never_evaluated(self, hosted, monkeypatch):
        import threading
        release = threading.Event()

        def stuck(url, timeout=8, *, public_only=False):
            hosted.fetches.append((url, public_only))
            release.wait(30)
            return hosted.fetch
        monkeypatch.setattr(hosted.server, "fetch_and_classify", stuck)
        monkeypatch.setattr(hosted.server, "_JD_FETCH_DEADLINE", 0.2)
        try:
            assert hosted.run(hosted.c) == {"status": "error",
                                            "error": hosted.server._JD_TOO_SLOW}
            assert hosted.calls == []
            # Freed while the fetch is still stuck: the next one is accepted.
            assert hosted.server._add_job_running is None
        finally:
            release.set()

    @pytest.mark.parametrize("fetch, error", [
        (("uncertain", "request error: timed out", ""),
         "Couldn't read that page. Paste the job description and try again."),
        (("active", "apply control visible", "<body>Apply now</body>"),
         "Couldn't read that page. Paste the job description and try again."),
        (("throttled", "HTTP 429 (rate-limited / sign-in wall)", "<html></html>"),
         "The job site wouldn't let the server read that page. Paste the job description "
         "into the box and try again."),
        (("expired", "HTTP 404", "<body>gone</body>"), "This posting looks closed (HTTP 404)."),
        (("expired", "body: this job has expired", READABLE_PAGE),
         "This posting looks closed (the page says it's no longer open)."),
        ("blocked", "That link points to an address inside this network, so the server "
                    "won't open it."),
        (ImportError("No module named 'requests'"),
         "This server can't open links yet — paste the job description instead."),
    ], ids=["empty", "too-short", "throttled", "expired-404", "expired-body", "blocked",
            "no-requests"])
    def test_an_unreadable_page_is_never_evaluated(self, hosted, fetch, error):
        from pipeline import net_guard
        hosted.fetch = net_guard.BlockedURL(net_guard.R_INTERNAL) if fetch == "blocked" else fetch
        assert hosted.run(hosted.c) == {"status": "error", "error": error}
        assert hosted.calls == []
        assert hosted.fetches and all(public for _, public in hosted.fetches)

    def test_a_provider_failure_is_a_sentence(self, hosted, capsys):
        hosted.answer = RuntimeError("Error code: 401 invalid x-api-key")
        done = hosted.run(hosted.c)
        assert done["status"] == "error"
        assert "401" not in done["error"] and "ask whoever runs this server" in done["error"]
        assert "invalid x-api-key" in capsys.readouterr().out    # the admin's log has it

    def test_an_incomplete_evaluation_is_a_sentence(self, hosted, capsys):
        hosted.answer = TestAddJobIncompleteEvaluation.TAGLESS
        done = hosted.run(hosted.c)
        assert done == {"status": "error", "error": hosted.server._OWNER_EVAL_FAILED}
        assert "the model reported a failed evaluation" in capsys.readouterr().out

    def test_a_crash_is_a_sentence(self, hosted, monkeypatch, capsys):
        def explode(provider, model, **_):
            raise RuntimeError("caller would not build")
        monkeypatch.setattr(hosted.server, "_build_caller", explode)
        done = hosted.run(hosted.c)
        assert done == {"status": "error", "error": hosted.server._OWNER_CRASHED}
        assert "caller would not build" in capsys.readouterr().out

    def test_an_unclean_merge_asks_for_the_admin(self, hosted):
        hosted.merged = False
        result = hosted.run(hosted.c)["result"]
        assert result["merged"] is False
        assert result["merge_note"] == ("It was evaluated but isn't on your board yet. Ask "
                                        "whoever runs this server to check it.")

    def test_an_unclean_merge_that_landed_the_role_says_so(self, hosted, monkeypatch):
        apps = hosted.co / "data" / "applications.md"

        def merge(co):
            apps.write_text(apps.read_text(encoding="utf-8") + ADD_JOB_ROW, encoding="utf-8")
            return False
        monkeypatch.setattr(hosted.server, "run_merge_tracker", merge)
        result = hosted.run(hosted.c)["result"]
        assert result["merged"] is False
        assert result["merge_note"] == ("It's on your board, but the server's tracker needs "
                                        "a look. Ask whoever runs this server to check it.")


@pytest.mark.parametrize("url", [
    "https://jobs.example.com/search/?currentJobId=4419521927",
    "https://linkedin.com.example.net/jobs/search/?currentJobId=4419521927",
    "https://www.linkedin.com/jobs/search/?currentJobId=4419521927x",
    "https://notlinkedin.com/comm/jobs/view/4419521927",
    "https://jobs.example.com/search?vjk=abc123def4567890",
    "https://www.indeed.com/jobs?q=nurse&vjk=abc%27%20OR%201",
], ids=["currentjobid-elsewhere", "lookalike-host", "not-a-number", "comm-elsewhere",
        "vjk-elsewhere", "vjk-not-a-key"])
def test_a_job_id_counts_only_on_its_own_site(url):
    """The two LinkedIn spellings and Indeed's `vjk` are read under the same
    host and charset rules as the links screen.py already reads, so another
    site's parameter never makes two postings one."""
    from pipeline.screen import board_posting_key, linkedin_guest_jd_url, posting_key
    key = posting_key(url)
    assert board_posting_key(url) is None
    assert "jobs-guest" not in key and not key.startswith("indeed:"), key
    assert linkedin_guest_jd_url(url) is None


def test_closed_reasons_are_said_for_a_person():
    """_closed_because reads classify_liveness's reason prefixes; each one it
    knows must still be one screen.py produces, or it quietly stops applying."""
    from pipeline.app import server
    from pipeline.screen import classify_liveness
    padding = " filler" * 80
    for args in [(200, "https://x.example/jobs?error=true", padding),
                 (200, "https://x.example/jobs/1", "this job has expired" + padding),
                 (200, "https://x.example/jobs", "12 jobs found" + padding)]:
        result, reason = classify_liveness(*args)
        assert result == "expired", (args, reason)
        assert server._closed_because(reason) != reason, reason


class TestCapabilitiesFeatures:
    """/api/capabilities carries features.report, judged for the caller: a
    local page gets the local view, a remote owner the hosted one."""

    def test_a_local_page_gets_the_local_view(self, client):
        add_job = client.get("/api/capabilities").json()["features"]["add_job"]
        assert set(add_job) == {"available", "missing", "limits", "who", "message",
                                "paste_only"}
        assert add_job["available"] is False and add_job["who"] == "you"
        assert add_job["message"].startswith("No LLM provider configured")

    def test_a_local_page_ready_to_evaluate(self, client, monkeypatch):
        from pipeline.app import server
        _ready_to_evaluate(server, monkeypatch)
        add_job = client.get("/api/capabilities").json()["features"]["add_job"]
        assert add_job["available"] is True and add_job["message"] == ""

    def test_the_owner_gets_the_hosted_view(self, owner, monkeypatch):
        _ready_to_evaluate(owner.module, monkeypatch)    # not hosted-ready: no merge
        add_job = owner.client().get("/api/capabilities").json()["features"]["add_job"]
        assert add_job["available"] is False and add_job["who"] == "admin"
        assert add_job["message"].endswith("Ask whoever runs this server.")

    def test_the_owner_on_a_ready_board(self, owner, monkeypatch):
        _ready_to_evaluate(owner.module, monkeypatch, hosted=True)
        add_job = owner.client().get("/api/capabilities").json()["features"]["add_job"]
        assert add_job["available"] is True, add_job

    def test_run_and_recheck_ride_along(self, owner, monkeypatch):
        """The page explains a click on either from these, as the routes'
        own pre-flights refuse with them."""
        monkeypatch.delenv("JOB_SEARCH_REPO", raising=False)
        feats = owner.client().get("/api/capabilities").json()["features"]
        assert feats["run_daily"]["available"] is False
        assert feats["run_daily"]["message"].endswith("Ask whoever runs this server.")
        assert set(feats["recheck"]) == {"available", "missing", "limits", "who", "message"}


def _workflow_run(workflow, status, **fields):
    """A run as gh.recent_runs answers it."""
    return {"id": 9, "path": f".github/workflows/{workflow}", "status": status,
            "conclusion": None, "event": "workflow_dispatch",
            "created_at": "2026-12-08T12:00:00Z", "run_started_at": None,
            "updated_at": "2026-12-08T12:00:00Z",
            "html_url": "https://github.com/octo-cat/job-search/actions/runs/9",
            "workflow": workflow, **fields}


class TestRunNow:
    """▶ Run now on a hosted board: the owner starts a search on their own
    copy's minutes. It is refused while a run of the pipeline-state group is in
    the way (GitHub cancels a queued run of the group for the next), and an
    owner never reads gh's text — a sentence that says who can fix it, with
    gh's text in the server's log."""

    @staticmethod
    def _github(module, monkeypatch, runs=()):
        """gh there, the copy named, `runs` listed; returns the dispatches."""
        monkeypatch.setattr(module.gh, "_resolve_gh", lambda: "/usr/bin/gh")
        monkeypatch.setenv("JOB_SEARCH_REPO", "octo-cat/job-search")

        def recent_runs(*a, **k):
            if runs and isinstance(runs[0], Exception):
                raise runs[0]
            return list(runs)
        monkeypatch.setattr(module.gh, "recent_runs", recent_runs)
        sent = []
        monkeypatch.setattr(module.gh, "trigger_workflow", lambda *a: sent.append(a))
        return sent

    def test_the_owner_starts_a_search(self, owner, monkeypatch):
        sent = self._github(owner.module, monkeypatch)
        r = owner.client().post("/api/run")
        assert r.status_code == 200, r.text
        assert sent == [(state_sync.DAILY_WORKFLOW,)]

    def test_a_run_in_the_way_is_a_409_naming_it(self, owner, monkeypatch):
        sent = self._github(owner.module, monkeypatch, [_workflow_run("edit-tracker.yml",
                                                                      "pending")])
        r = owner.client().post("/api/run")
        assert r.status_code == 409
        assert r.json() == {
            "detail": "Your status changes are being saved to GitHub right now — try again in "
                      "a minute or two.",
            "busy": [{"workflow": "edit-tracker.yml", "status": "pending",
                      "created_at": "2026-12-08T12:00:00Z",
                      "url": "https://github.com/octo-cat/job-search/actions/runs/9"}]}
        assert sent == []

    GH_TEXT = "HTTP 502: Bad Gateway (https://api.github.com/repos/octo-cat/job-search/actions)"

    def test_runs_that_cannot_be_listed_are_a_sentence_for_the_owner(self, owner, monkeypatch,
                                                                    capsys):
        sent = self._github(owner.module, monkeypatch, [owner.module.gh.GhError(self.GH_TEXT)])
        r = owner.client().post("/api/run")
        assert r.status_code == 502
        assert r.json()["detail"] == owner.module._OWNER_RUN_FAILED
        assert "api.github.com" not in r.text
        assert self.GH_TEXT in capsys.readouterr().out          # the admin's to read
        assert sent == []

    @pytest.mark.parametrize("error, said", [
        ("HTTP 403: Resource not accessible by integration",
         "The GitHub token this board uses can't read or write your copy's workflow runs. Ask "
         "whoever runs this server to give it Actions read and write."),
        ("HTTP 401: Bad credentials",
         "This board's GitHub sign-in isn't working. Ask whoever runs this server to check "
         "its GitHub token."),
    ])
    def test_a_token_problem_says_which(self, owner, monkeypatch, error, said):
        self._github(owner.module, monkeypatch)

        def refused(*a):
            raise owner.module.gh.GhError(error)
        monkeypatch.setattr(owner.module.gh, "trigger_workflow", refused)
        r = owner.client().post("/api/run")
        assert r.status_code == 502 and r.json()["detail"] == said

    def test_not_ready_is_the_features_sentence_and_asks_github_nothing(self, owner,
                                                                       monkeypatch):
        sent = self._github(owner.module, monkeypatch)
        monkeypatch.delenv("JOB_SEARCH_REPO")
        monkeypatch.setattr(owner.module.gh, "recent_runs",
                            lambda *a, **k: pytest.fail("asked GitHub on a board not ready"))
        r = owner.client().post("/api/run")
        assert r.status_code == 503
        assert r.json()["detail"] == ("This server can't start a search yet (it doesn't know "
                                      "which GitHub copy is yours). Ask whoever runs this "
                                      "server.")
        assert sent == []

    @pytest.mark.parametrize("path", ["/api/run", "/api/recheck-liveness"])
    def test_another_sign_in_is_told_it_is_the_owners(self, owner, path):
        r = owner.client(login="someone-else").post(path)
        assert r.status_code == 403
        assert r.json()["detail"].startswith("Only this board's owner can do that")

    def test_the_status_says_what_the_last_run_took(self, owner, monkeypatch):
        last = _workflow_run("daily-pipeline.yml", "completed", conclusion="success",
                             run_started_at="2026-12-07T12:00:00Z",
                             created_at="2026-12-07T12:00:00Z",
                             updated_at="2026-12-07T12:31:00Z")
        self._github(owner.module, monkeypatch, [last])
        r = owner.client().get("/api/run/status")
        assert r.status_code == 200
        from pipeline.daily_digest import MONTHLY_MINUTES      # the digest's own figure
        assert r.json() == {"busy": [], "detail": "", "monthly_minutes": MONTHLY_MINUTES, "last": {
            "created_at": "2026-12-07T12:00:00Z", "started_at": "2026-12-07T12:00:00Z",
            "updated_at": "2026-12-07T12:31:00Z", "conclusion": "success", "minutes": 31,
            "url": last["html_url"]}}

    def test_the_status_is_an_open_read(self, owner, monkeypatch):
        """Run times and links only, and a viewer's Refresh asks GitHub too."""
        self._github(owner.module, monkeypatch)
        assert owner.client(login=None).get("/api/run/status").status_code == 200
        assert "/api/run/status" in owner.module._OPEN_READS

    @pytest.mark.parametrize("login", [OWNER_LOGIN, None], ids=["the-owner", "a-viewer"])
    def test_a_status_github_will_not_give_is_a_sentence_on_a_hosted_board(
            self, owner, monkeypatch, login):
        """An open read, so not only the owner reads it there."""
        self._github(owner.module, monkeypatch, [owner.module.gh.GhError(self.GH_TEXT)])
        r = owner.client(login=login).get("/api/run/status")
        assert r.status_code == 502
        assert r.json()["detail"] == owner.module._OWNER_RUN_STATUS_FAILED

    def test_locally_the_status_failure_is_ghs_text(self, client, monkeypatch):
        from pipeline.app import server
        self._github(server, monkeypatch, [server.gh.GhError(self.GH_TEXT)])
        r = client.get("/api/run/status")
        assert r.status_code == 502 and self.GH_TEXT in r.json()["detail"]

    def test_push_waits_for_a_queued_run(self, client, monkeypatch):
        """In every mode: GitHub keeps one pending run per group, so Push's
        Edit Tracker would cancel a queued daily. The change stays pending."""
        from pipeline import state_sync as ss
        from pipeline.app import data, server
        _pulled_before()
        monkeypatch.setattr(server.gh, "latest_successful_run", lambda *a, **k: None)
        sent = self._github(server, monkeypatch, [_workflow_run("daily-pipeline.yml",
                                                                "pending")])
        assert client.post("/api/status", json={"num": "1", "status": "Applied"}).status_code == 200
        r = client.post("/api/push-status")
        assert r.status_code == 409
        assert r.json()["detail"] == ss.PUSH_WOULD_CANCEL.format(what="A search")
        assert sent == [] and len(data.load_status_overrides()) == 1

    def test_a_push_behind_a_running_search_says_so(self, client, monkeypatch):
        """Its Edit Tracker waits on GitHub as the group's pending run until
        the search ends, where a run from outside the board cancels it: the
        answer carries the sentence the page shows."""
        from pipeline import state_sync as ss
        from pipeline.app import server
        _pulled_before()
        monkeypatch.setattr(server.gh, "latest_successful_run", lambda *a, **k: None)
        sent = self._github(server, monkeypatch, [_workflow_run("daily-pipeline.yml",
                                                                "in_progress")])
        assert client.post("/api/status", json={"num": "1", "status": "Applied"}).status_code == 200
        body = client.post("/api/push-status").json()
        assert body["pushed"] == 1 and len(sent) == 1
        assert body["queued_behind"] == ss.QUEUED_BEHIND.format(
            what="the search running there now")


class TestCliSkillsScrubTheProfile:
    """Both routes that hand out a CLI-skill command scrub profile.yml first
    (#227; the scrub's own contract is tests/test_batch_common.py::
    TestScrubEveryCheckout): once, before the command is built, for the
    CAREER_OPS_PATH checkout."""

    @pytest.mark.parametrize("route", ["run", "launch"])
    def test_each_route_scrubs_before_building_the_command(self, client, tmp_path,
                                                           monkeypatch, route):
        from pipeline.app import server
        events = []
        monkeypatch.setattr(server, "scrub_profile_yml_files",
                            lambda co: events.append(("scrub", co)))
        monkeypatch.setattr(server.skills, "skill_command",
                            lambda *a, **k: events.append("command") or "true")
        monkeypatch.setattr(server.skills, "cli_available", lambda: True)
        monkeypatch.setattr(server.skills, "terminal_available", lambda: True)
        monkeypatch.setattr(server.skills, "launch_in_terminal", lambda command, cwd: {})
        if route == "run":
            r = client.post("/api/skills/run", json={"skill": "apply", "num": "1", "path": "cli"})
        else:
            r = client.post("/api/skills/launch", json={"skill": "apply", "num": "1"})
        assert r.status_code == 200, r.text
        assert events == [("scrub", tmp_path / "career-ops"), "command"]

    @pytest.mark.by_hand
    @pytest.mark.parametrize("route", ["run", "launch"])
    def test_the_apply_assistant_is_not_started_on_linkedin(self, client, monkeypatch, route):
        """It fills the form in, which LinkedIn and Indeed forbid; the résumé
        skills open no form, so they still run."""
        from pipeline import handoff
        from pipeline.app import server
        (server._career_ops_local() / "data" / "applications.md").write_text(KIT_TRACKER, encoding="utf-8")
        monkeypatch.setattr(server.skills, "cli_available", lambda: True)
        monkeypatch.setattr(server.skills, "terminal_available", lambda: True)
        monkeypatch.setattr(server.skills, "launch_in_terminal", lambda command, cwd: {})
        def ask(skill):
            body = {"skill": skill, "num": "1", **({"path": "cli"} if route == "run" else {})}
            return client.post(f"/api/skills/{route}", json=body)
        refused = ask("apply")
        assert refused.status_code == 409 and refused.json()["detail"] == handoff.BY_HAND
        assert ask("interview-prep").status_code == 200

    @pytest.mark.by_hand
    @pytest.mark.parametrize("url,code", [("https://jobs.lever.co/globex/1", 409), ("https://careers.globex.example/1", 200)])
    def test_a_role_whose_notes_have_no_link_is_judged_by_its_report(self, client, monkeypatch, url, code):
        from pipeline.app import server
        co = server._career_ops_local()
        (co / "data" / "applications.md").write_text(
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n|---|---|---|---|---|---|---|---|---|\n"
            "| 1 | 2026-12-01 | Globex | Analyst | 4.5/5 | Evaluated | - | [077](reports/077-globex.md) | good fit |\n",
            encoding="utf-8")
        (co / "reports").mkdir(exist_ok=True)
        (co / "reports" / "077-globex.md").write_text(f"# Evaluation\n\n**URL:** {url}\n\n---\n", encoding="utf-8")
        monkeypatch.setattr(server.skills, "cli_available", lambda: True)
        assert client.post("/api/skills/run", json={"skill": "apply", "num": "1", "path": "cli"}).status_code == code


# ── Markdown résumés and the tailoring-guidance import ────────────────────────

from pipeline.resume_text import RENDERED_RESUME_PDF  # noqa: E402

_MD_RESUME = b"# Jane Q. Example\n\njane@example.com\n\n## Experience\n- Cut waits **32%**\n"


@pytest.fixture
def md_wizard(client, tmp_path, mocker, monkeypatch):
    """The wizard's submit with gh stubbed and ROOT on a tmp dir, the real
    extractors, and the generator's payload captured."""
    from pipeline.app import server
    monkeypatch.delenv("RESUME_PATH", raising=False)
    root = tmp_path / "root"
    root.mkdir()
    mocker.patch.object(server, "ROOT", root)
    mocker.patch.object(server.gh, "repo_visibility", return_value="PRIVATE")
    mocker.patch.object(server.gh, "current_repo", return_value="me/private")
    mocker.patch.object(server.gh, "set_secret")
    mocker.patch.object(server.gh, "set_variable")
    mocker.patch.object(server.onboard, "collect_secret_blobs", return_value={})
    gen = mocker.patch.object(server.onboard, "run_generation", return_value={"ok": True})
    return {"client": client, "root": root, "gen": gen}


def _post_md(c, name="Jane_Resume.md", data=_MD_RESUME):
    import json as _json
    return c.post("/api/onboard", files={"resume": (name, data, "text/markdown")},
                  data={"form": _json.dumps({"name": "Jane"})})


class TestOnboardMarkdownResume:
    """A Markdown résumé is kept as written (resumes/resume.md), read as text
    for scoring (resume.txt), seeds cv.md as itself, and gets a base PDF
    rendered for application uploads into a folder of its own."""

    def test_a_docx_upload_still_retires_the_markdown(self, md_wizard, monkeypatch):
        """Any other upload must, or resume.md would keep leading the probe."""
        from pipeline.app import server
        monkeypatch.setattr(server.onboard, "extract_resume_text", lambda data, name: "docx text")
        resumes = md_wizard["root"] / "resumes"
        resumes.mkdir()
        (resumes / "resume.md").write_bytes(_MD_RESUME)
        r = md_wizard["client"].post("/api/onboard", files={"resume": ("cv.docx", b"PK", "application/octet-stream")},
                                     data={"form": '{"name": "Jane"}'})
        assert r.status_code == 200, r.text
        assert not (resumes / "resume.md").exists() and (resumes / "resume.docx").exists()

    def test_a_resume_path_elsewhere_is_said(self, md_wizard, fake_soffice, monkeypatch, tmp_path):
        """RESUME_PATH outranks the upload (#278): say so rather than let the
        person believe the upload is what gets scored and sent."""
        fake_soffice()
        other = tmp_path / "elsewhere.docx"
        other.write_bytes(b"PK")
        monkeypatch.setenv("RESUME_PATH", str(other))
        r = _post_md(md_wizard["client"])
        assert r.status_code == 200, r.text
        assert any("RESUME_PATH in .env names" in w for w in r.json()["warnings"])

    def test_writes_resume_md_txt_and_a_rendered_pdf(self, md_wizard, fake_soffice):
        fake_soffice()
        resumes = md_wizard["root"] / "resumes"
        resumes.mkdir()
        (resumes / "resume.docx").write_bytes(b"PK an older resume")
        (resumes / "resume.pdf").write_bytes(b"%PDF an older resume")
        r = _post_md(md_wizard["client"])
        assert r.status_code == 200, r.text
        assert r.json()["warnings"] == []
        assert (resumes / "resume.md").read_bytes() == _MD_RESUME
        assert (resumes / "resume.txt").read_text(encoding="utf-8").startswith("Jane Q. Example\n")
        assert (md_wizard["root"] / RENDERED_RESUME_PDF).read_bytes() == b"%PDF-1.4 rendered"
        # Markdown leads the probe, so the files beside it stay, as exports: the
        # upload a failed render falls back to.
        assert sorted(p.name for p in resumes.iterdir()) == [
            "rendered", "resume.docx", "resume.md", "resume.pdf", "resume.txt"]
        payload = md_wizard["gen"].call_args[0][1]
        assert payload["resumeMarkdown"] == _MD_RESUME.decode()
        assert "**" not in payload["resumeText"]

    def test_no_libreoffice_still_saves_and_says_so(self, md_wizard, fake_soffice):
        fake_soffice(available=False)
        r = _post_md(md_wizard["client"])
        assert r.status_code == 200, r.text
        (warning,) = r.json()["warnings"]
        assert "No upload PDF could be rendered" in warning and "LibreOffice" in warning
        assert (md_wizard["root"] / "resumes" / "resume.md").exists()
        assert not (md_wizard["root"] / RENDERED_RESUME_PDF).exists()

    def test_a_dot_markdown_upload_is_kept_as_resume_md(self, md_wizard, fake_soffice):
        fake_soffice()
        assert _post_md(md_wizard["client"], name="cv.markdown").status_code == 200
        resumes = md_wizard["root"] / "resumes"
        assert (resumes / "resume.md").exists() and not (resumes / "resume.markdown").exists()

    def test_non_utf8_markdown_is_a_clear_400(self, md_wizard, fake_soffice):
        fake_soffice()
        r = _post_md(md_wizard["client"], data="# Jos\xe9".encode("cp1252"))
        assert r.status_code == 400 and "UTF-8" in r.json()["detail"]

    def test_re_picking_the_same_file_is_not_re_rendered(self, md_wizard, fake_soffice):
        calls = fake_soffice()
        assert _post_md(md_wizard["client"]).status_code == 200
        assert _post_md(md_wizard["client"]).status_code == 200
        assert len(calls) == 1

    def test_an_edit_mode_save_keeps_seeding_cv_md_from_the_markdown(self, md_wizard, fake_soffice):
        """No upload: the Markdown on file still seeds cv.md, or every later
        Save would rebuild cv.md from plain text — and a missing PDF is
        rendered."""
        import json as _json
        fake_soffice()
        resumes = md_wizard["root"] / "resumes"
        resumes.mkdir()
        (resumes / "resume.md").write_bytes(_MD_RESUME)
        (resumes / "resume.txt").write_text("Jane Q. Example", encoding="utf-8")
        r = md_wizard["client"].post("/api/onboard", data={"form": _json.dumps({"name": "Jane"})})
        assert r.status_code == 200, r.text
        assert md_wizard["gen"].call_args[0][1]["resumeMarkdown"] == _MD_RESUME.decode()
        assert (md_wizard["root"] / RENDERED_RESUME_PDF).exists()

    def test_a_pdf_upload_carries_no_markdown(self, md_wizard, monkeypatch):
        from pipeline.app import server
        monkeypatch.setattr(server.onboard, "extract_resume_text", lambda data, name: "pdf text")
        r = _onboard_post(md_wizard["client"], {"name": "Jane"})
        assert r.status_code == 200, r.text
        assert "resumeMarkdown" not in md_wizard["gen"].call_args[0][1]
        assert r.json()["warnings"] == []


class TestTheCvComesFromTheWholeResume:
    """What the Save says about cv.md, and what an edit-mode Save does for a copy
    whose cv.md an older setup built without the jobs."""

    def test_what_the_generator_says_reaches_the_person(self, md_wizard):
        said = "No work experience heading was found in your résumé."
        md_wizard["gen"].return_value = {"ok": True, "warnings": [said]}
        resumes = md_wizard["root"] / "resumes"
        resumes.mkdir()
        (resumes / "resume.txt").write_text("Jane\nAcme", encoding="utf-8")
        r = md_wizard["client"].post("/api/onboard", data={"form": '{"name": "Jane"}'})
        assert r.status_code == 200 and r.json()["warnings"] == [said], r.text

    @needs_npm_packages
    def test_an_edit_mode_save_rebuilds_a_short_cv(self, md_wizard, mocker, monkeypatch):
        """No upload: cv.md is built again from the résumé on file, and a
        PROFILE.md nobody edited follows it; an edited one is the person's."""
        from pipeline import handoff
        from pipeline.app import server
        root = md_wizard["root"]
        mocker.stop(md_wizard["gen"])                # the real generator
        _node_workdir(root)
        co, out = root / "career-ops", root / "handoff"
        monkeypatch.setenv("CAREER_OPS_PATH", str(co))
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(out))
        monkeypatch.setattr(server, "_maybe_generate_article_digest", lambda *a, **k: None)
        (root / "resumes").mkdir()
        (root / "resumes" / "resume.txt").write_text(
            "Jane\nWork Experience\nBirch Clinic, 2021 to 2025\nCertifications\nCHAA\n", encoding="utf-8")
        (co / "cv.md").write_text("# Jane\n\n## Skills\n\nEpic\n", encoding="utf-8")
        handoff.bootstrap_handoff_dir(out, career_ops=co)

        def save():
            r = md_wizard["client"].post("/api/onboard", data={"form": '{"name": "Jane"}'})
            assert r.status_code == 200 and r.json()["warnings"] == [], r.text
            return ((co / "cv.md").read_text(encoding="utf-8"),
                    (out / "PROFILE.md").read_text(encoding="utf-8"))

        for text in save():
            assert "Birch Clinic, 2021 to 2025" in text and "CHAA" in text
        (out / "PROFILE.md").write_text("# Mine\n", encoding="utf-8")
        assert save()[1] == "# Mine\n"


class TestExtractTextEndpoint:
    """POST /api/onboard/extract-text — the tailoring-guidance import. The text
    comes back for the wizard to put in the box; nothing is written."""

    def _post(self, c, data, filename):
        return c.post(f"/api/onboard/extract-text?filename={filename}", content=data)

    def test_markdown_comes_back_as_written(self, client):
        r = self._post(client, b"# Prefs\n- **Lead** with outcomes\n", "prefs.md")
        assert r.status_code == 200, r.text
        assert r.json() == {"text": "# Prefs\n- **Lead** with outcomes", "truncated": False,
                            "chars": 32, "limit": 8000}

    def test_unsupported_empty_and_textless_are_400(self, client):
        assert self._post(client, b"x", "g.rtf").status_code == 400
        assert self._post(client, b"", "g.md").status_code == 400
        assert self._post(client, b"  \n ", "g.txt").status_code == 400

    def test_an_unsupported_format_is_refused_before_the_body_is_read(self, client, monkeypatch):
        from pipeline.app import server
        monkeypatch.setattr(server.onboard, "GUIDANCE_IMPORT_MAX_BYTES", 64)
        r = self._post(client, b"x" * 65, "g.rtf")
        assert r.status_code == 400 and "Unsupported" in r.json()["detail"]

    def test_oversized_is_413_before_extraction(self, client, monkeypatch):
        from pipeline.app import server
        monkeypatch.setattr(server.onboard, "GUIDANCE_IMPORT_MAX_BYTES", 64)
        monkeypatch.setattr(server.onboard, "import_guidance_text",
                            lambda *a: pytest.fail("an oversized upload must not be extracted"))
        assert self._post(client, b"x" * 65, "g.txt").status_code == 413

    def test_nothing_is_written(self, client, tmp_path, monkeypatch):
        from pipeline.app import server
        root = tmp_path / "root"
        root.mkdir()
        monkeypatch.setattr(server, "ROOT", root)
        before = sorted(p for p in tmp_path.rglob("*"))
        assert self._post(client, b"Lead with outcomes.", "g.txt").status_code == 200
        assert sorted(p for p in tmp_path.rglob("*")) == before
        assert not (tmp_path / "career-ops" / "config" / "tailoring.md").exists()

    def test_a_cross_origin_post_is_refused(self, client):
        r = client.post("/api/onboard/extract-text?filename=g.txt", content=b"x",
                        headers={"Origin": "https://evil.example"})
        assert r.status_code == 403

    def test_a_lan_peer_is_refused(self, lan):
        r = lan.peer(LAN_PEER).post("/api/onboard/extract-text?filename=g.txt", content=b"x")
        assert r.status_code == 403
        assert "loopback-only" in r.json()["detail"]


class TestSaveSeedsTheLivingProfile:
    """The wizard's Save is when the CV and profile come into existence, so it
    seeds PROFILE.md, and on a copy set up before its CV it replaces the blank
    one setup left (#283), before the upload reads it."""

    def test_the_blank_seed_is_replaced_before_it_is_uploaded(self, md_wizard, fake_soffice,
                                                              monkeypatch, tmp_path):
        from pipeline import handoff
        from pipeline.app import server
        fake_soffice()
        co = md_wizard["root"] / "career-ops"
        (co / "config").mkdir(parents=True)
        (co / "cv.md").write_text("# Jane Q. Example\n\n## Experience\n- Cut waits 32%\n", encoding="utf-8")
        (co / "config" / "profile.yml").write_text("candidate:\n  full_name: Jane Q. Example\n",
                                                   encoding="utf-8")
        out = tmp_path / "handoff"
        out.mkdir()
        (out / handoff.HANDOFF_PROFILE).write_text(handoff.render_profile_md(), encoding="utf-8")
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(out))
        monkeypatch.setenv("CAREER_OPS_PATH", str(co))
        seen = {}

        def collect(root):        # the fixture's mock, so its own teardown restores it
            seen["profile"] = (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8")
            return {}
        server.onboard.collect_secret_blobs.side_effect = collect
        r = _post_md(md_wizard["client"])
        assert r.status_code == 200, r.text
        assert "Jane Q. Example" in seen["profile"] and "Cut waits 32%" in seen["profile"]


# ── The Setup wizard on a hosted board, and what it shares with Add-Job ─────

OWNER_ROUTES = [("POST", "/api/onboard"), ("POST", "/api/onboard/parse-resume"),
                ("POST", "/api/onboard/extract-text"), ("POST", "/api/onboard/local-config")]
OWNER_SENTENCE = ("Only this board's owner can do that, and this sign-in isn't theirs. If "
                  "it should be, ask whoever runs this server.")
DENIED = ("HTTP 403: Resource not accessible by personal access token "
          "(https://api.github.com/repos/pat/job-search/actions/secrets?per_page=100)")


class TestOwnerReachesTheWizard:
    """The wizard's Save, its two upload probes and its local settings are the
    owner's on their board; a viewer, automation and another login are told
    the owner could."""

    @pytest.mark.parametrize("method, path", OWNER_ROUTES)
    def test_the_owner_gets_past_the_gate(self, owner, method, path):
        assert (method, path) in owner.module._OWNER_MUTABLE
        r = _past_the_gate(owner.client(), path)
        assert r.status_code != 403, f"{path}: {r.text}"

    @pytest.mark.parametrize("method, path", OWNER_ROUTES)
    @pytest.mark.parametrize("login", [None, "someone-else"], ids=["no-login", "another-login"])
    def test_anyone_else_is_told_the_owner_could(self, owner, method, path, login):
        r = _past_the_gate(owner.client(login=login), path)
        assert r.status_code == 403 and r.json()["detail"] == OWNER_SENTENCE

    def test_a_lan_viewer_on_a_board_without_an_owner_is_still_refused(self, lan):
        for _, path in OWNER_ROUTES:
            r = _past_the_gate(lan.peer(LAN_PEER), path)
            assert r.status_code == 403 and "loopback-only" in r.json()["detail"], path

    def test_the_startup_line_names_the_reads_too(self, monkeypatch, capsys):
        from pipeline.app import server
        env = TestRemoteOwnerStartupRefusal._env(server, "valid")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        try:
            importlib.reload(server)
            out = capsys.readouterr().out
            assert "POST /api/onboard/local-config" in out
            assert "/api/onboard/load-config" in out
        finally:
            TestRemoteOwnerStartupRefusal._reload_clean(server, monkeypatch, env)


class TestRefusedFieldsAreOnThePage:
    def test_each_refused_field_is_a_settings_field_with_a_control_on_the_wizard(self):
        """mode.refused_fields hands the page a control id per field; a field
        renamed, or a control id gone from onboard.html, would leave a control
        the route refuses on screen."""
        from pipeline.app import server
        html = (server.STATIC_DIR / "onboard.html").read_text(encoding="utf-8")
        assert server._OWNER_REFUSED_FIELDS
        for field, (cid, words) in server._OWNER_REFUSED_FIELDS.items():
            assert field in server.LocalConfigRequest.model_fields, field
            assert f'id="{cid}"' in html, cid
            assert words


class TestProvidersForTheOwner:
    """The providers payload is the wizard's probe of this server: an owner is
    told only what is about them."""

    SERVER_ONLY = ("batch_cli", "handoff_submit_policy", "handoff_out_dir",
                   "gemini_limits_path")

    def test_the_owner_gets_no_server_detail(self, owner, monkeypatch):
        server = owner.module
        monkeypatch.setenv("GEMINI_API_KEY", "admins-key")
        monkeypatch.setattr(server, "_ENV_BEFORE_DOTENV", frozenset({"GEMINI_API_KEY"}))
        body = owner.client().get("/api/onboard/providers").json()
        assert "cli_tools" not in body and "submit_policies" not in body
        assert {"ollama", "claude-code"}.isdisjoint(p["name"] for p in body["api_providers"])
        assert {"ollama", "claude-code"}.isdisjoint(body["provider_defaults"])
        for key in self.SERVER_ONLY:
            assert key not in body["current"], key
        gemini = next(p for p in body["api_providers"] if p["name"] == "gemini")
        assert gemini == {"name": "gemini", "configured": True, "key_var": "GEMINI_API_KEY",
                          "default_model": server.PROVIDER_DEFAULTS["gemini"],
                          "admin_key": True}
        assert all(p["admin_key"] is False for p in body["api_providers"] if p is not gemini)
        assert "admins-key" not in json.dumps(body)

    def test_a_local_page_keeps_everything(self, client):
        body = client.get("/api/onboard/providers").json()
        assert body["cli_tools"] and body["submit_policies"]
        assert "ollama" in {p["name"] for p in body["api_providers"]}
        (entry,) = [p for p in body["api_providers"] if p["name"] == "claude-code"]
        assert entry == {"name": "claude-code", "configured": entry["configured"], "key_var": "",
                         "default_model": "claude-opus-5-6", "missing": "not installed",
                         "note": "your Claude plan"}
        for key in self.SERVER_ONLY:
            assert key in body["current"], key
        assert all("admin_key" not in p for p in body["api_providers"])


def _status(c):
    r = c.get("/api/onboard/status")
    assert r.status_code == 200, r.text
    return r.json()


class TestOnboardStatusAccess:
    """A board token from before the wizard opened has no Secrets or Variables
    permission. The status says so in a sentence, and still hands the page
    what it could read, instead of a 502 carrying gh's text."""

    @pytest.fixture
    def reads(self, client, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from pipeline.app import server
        root = tmp_path / "root"
        root.mkdir()
        monkeypatch.setattr(server, "ROOT", root)
        monkeypatch.delenv("RESUME_PATH", raising=False)
        h = SimpleNamespace(server=server, root=root, secrets=["CV_MD_B64"],
                            variables={"DIGEST_MIN_SCORE": "4.5"}, failing={})

        def answer(name, value):
            def call():
                if name in h.failing:
                    raise server.gh.GhError(h.failing[name])
                return value() if callable(value) else value
            monkeypatch.setattr(server.gh, name, call)
        answer("current_repo", "pat/job-search")
        answer("repo_visibility", "PRIVATE")
        answer("list_secret_names", lambda: list(h.secrets))
        answer("list_variables", lambda: dict(h.variables))
        return h

    def test_everything_readable(self, reads, client):
        body = _status(client)
        assert body["secrets_readable"] is True and body["variables_readable"] is True
        assert body["token_problem"] is None
        assert body["has_provider"] is False and body["ready"] is False

    def test_secrets_the_token_cannot_read(self, reads, client):
        reads.failing["list_secret_names"] = DENIED
        body = _status(client)
        assert body["repo"] == "pat/job-search" and body["visibility"] == "PRIVATE"
        assert body["secrets_readable"] is False and body["secrets_present"] == []
        assert body["variables"] == {"DIGEST_MIN_SCORE": "4.5"}    # what was readable
        for unknown in ("has_provider", "ready", "has_digest_discord", "has_digest_email"):
            assert body[unknown] is None, unknown
        assert body["token_problem"] == reads.server.gh.access_problem(DENIED, about="secrets")
        assert "resource not accessible" not in body["token_problem"].lower()

    def test_the_owner_is_told_who_can_fix_it(self, reads, owner):
        reads.failing["list_secret_names"] = DENIED
        body = _status(owner.client())
        assert body["token_problem"] == reads.server.gh.access_problem(DENIED, hosted=True,
                                                                        about="secrets")
        assert "Ask whoever runs this server" in body["token_problem"]

    def test_variables_the_token_cannot_read(self, reads, client):
        reads.failing["list_variables"] = DENIED
        body = _status(client)
        assert body["variables_readable"] is False and body["variables"] == {}
        assert body["secrets_readable"] is True
        assert body["token_problem"] == reads.server.gh.access_problem(DENIED, about="variables")

    def test_no_repo_is_still_a_502_locally_with_ghs_text(self, reads, client):
        reads.failing["repo_visibility"] = "could not resolve host"
        r = client.get("/api/onboard/status")
        assert r.status_code == 502 and r.json()["detail"] == "could not resolve host"

    @pytest.mark.parametrize("error, sentence", [
        ("could not resolve host", "This board can't reach your GitHub copy right now"),
        ("HTTP 401: Bad credentials", "This board's GitHub sign-in isn't working"),
        ("HTTP 403: Resource not accessible by personal access token",
         "This board can't reach your GitHub copy right now"),
    ])
    def test_no_repo_is_a_sentence_for_the_owner(self, reads, owner, error, sentence):
        reads.failing["current_repo"] = error
        r = owner.client().get("/api/onboard/status")
        assert r.status_code == 502 and r.json()["detail"].startswith(sentence)
        assert error not in r.json()["detail"]

    @pytest.fixture
    def no_gh(self, monkeypatch, tmp_path):
        """A machine with no gh at all, met through the real gh._run."""
        from pipeline.app import gh
        monkeypatch.setattr(gh, "_run", REAL_GH_RUN)
        monkeypatch.delenv("GH_BIN", raising=False)
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        monkeypatch.setattr(gh, "_WIN_GH_FALLBACKS", ())
        monkeypatch.setenv("JOB_SEARCH_REPO", "pat/job-search")

    def test_no_gh_is_said_as_that_locally(self, no_gh, client):
        """Not as a sign-in failure: the not-found text ends with `gh auth
        login`, the step after installing, and read as prose it was one."""
        r = client.get("/api/onboard/status")
        assert r.status_code == 502
        assert r.json()["detail"].startswith("gh CLI not found")
        assert "GH_BIN" in r.json()["detail"]

    def test_no_gh_is_the_admins_on_a_board(self, no_gh, owner):
        from pipeline.app import server
        r = owner.client().get("/api/onboard/status")
        assert r.status_code == 502 and r.json()["detail"] == server._OWNER_NO_GH
        assert "sign-in" not in r.json()["detail"]

    def test_no_gh_is_said_as_that_by_the_save(self, no_gh, client):
        r = _onboard_post(client, {"name": "Pat"})
        assert r.status_code == 502 and r.json()["detail"].startswith("gh CLI not found")

    def test_says_what_a_save_from_here_would_replace(self, reads, client):
        reads.secrets = ["CV_MD_B64", "PROFILE_YML_B64", "SEARCH_CONFIG_B64"]
        (reads.root / "career-ops").mkdir()
        (reads.root / "career-ops" / "cv.md").write_text("# Pat", encoding="utf-8")
        body = _status(client)
        assert body["cloud_setup_not_here"] == [
            {"secret": "SEARCH_CONFIG_B64", "what": "your job search settings"},
            {"secret": "PROFILE_YML_B64", "what": "your profile"}]

    def test_nothing_to_replace_when_the_secrets_are_unreadable(self, reads, client):
        reads.failing["list_secret_names"] = DENIED
        assert _status(client)["cloud_setup_not_here"] == []


_BLOBS = {"SEARCH_CONFIG_B64": "AA", "RESUME_TXT_B64": "BB", "CV_MD_B64": "CC",
          "PROFILE_YML_B64": "DD"}
_EVERY_SETUP_SECRET = ["SEARCH_CONFIG_B64", "RESUME_TXT_B64", "CV_MD_B64", "PROFILE_YML_B64",
                       "GEMINI_API_KEY"]


@pytest.fixture
def saving(client, tmp_path, monkeypatch):
    """The wizard's Save with every outside call stood in and ROOT on a tmp
    dir. `h.secrets` is what the repo already has; `h.written` records each
    secret and variable set, `h.generated` each generator run, `h.pdfs` each
    base-PDF render and `h.digests` each digest; `h.post(c, form, resume)`."""
    import json as _json
    from types import SimpleNamespace
    from pipeline import resume_markdown
    from pipeline.app import server
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(server, "ROOT", root)
    monkeypatch.delenv("RESUME_PATH", raising=False)
    h = SimpleNamespace(server=server, root=root, secrets=[], written=[], generated=[],
                        pdfs=[], digests=[], gate=None, fail_on=None, generate_error=None,
                        deleted=[], after=None)

    def write(name, value):
        if h.fail_on == name:
            raise server.gh.GhError(DENIED)
        h.written.append(name)

    def delete(name):
        if h.fail_on == name:
            raise server.gh.GhError(DENIED)
        h.deleted.append(name)
        h.after = list(h.written)     # what GitHub had taken by then

    def generate(root_, payload, timeout=120):
        h.generated.append(payload)
        if h.gate is not None:
            assert h.gate.wait(10), "the test never opened the gate"
        if h.generate_error:
            raise server.onboard.OnboardError(h.generate_error)
        return {"ok": True}

    monkeypatch.setattr(server.gh, "repo_visibility", lambda: "PRIVATE")
    monkeypatch.setattr(server.gh, "current_repo", lambda: "pat/job-search")
    monkeypatch.setattr(server.gh, "list_secret_names", lambda: list(h.secrets))
    monkeypatch.setattr(server.gh, "set_secret", write)
    monkeypatch.setattr(server.gh, "set_variable", write)
    monkeypatch.setattr(server.gh, "delete_secret", delete)
    monkeypatch.setattr(server.onboard, "profile_master_too_big", lambda: False)
    monkeypatch.setattr(server.onboard, "extract_resume_text", lambda data, name: "resume text")
    monkeypatch.setattr(server.onboard, "run_generation", generate)
    monkeypatch.setattr(server.onboard, "collect_secret_blobs", lambda r: dict(_BLOBS))
    monkeypatch.setattr(server, "_maybe_generate_article_digest",
                        lambda *a, **k: h.digests.append(a))
    monkeypatch.setattr(resume_markdown, "ensure_base_pdf",
                        lambda r, path, **k: h.pdfs.append(path) or "")

    def post(c=None, form=None, resume=("resume.pdf", b"%PDF-1.4 fake")):
        files = {"resume": (resume[0], resume[1], "application/octet-stream")} if resume else None
        return (c or client).post("/api/onboard", files=files,
                                  data={"form": _json.dumps(form or {"name": "Pat"})})

    def nothing_written():
        return (not any(h.root.iterdir()) and h.generated == [] and h.pdfs == []
                and h.written == [] and h.digests == [])

    h.post, h.nothing_written = post, nothing_written
    return h


class TestAProfileTooBigForTheCloud:
    """A PROFILE.md past what a secret holds was skipped with a log line, so the
    cloud went on scoring against the copy sent before it, which outranks the CV
    and profile the same Save had just updated."""

    FORM = {"name": "Pat", "provider": "gemini", "api_key": "k", "batch_model": "m"}

    @pytest.fixture
    def big(self, saving, monkeypatch):
        monkeypatch.setattr(saving.server.onboard, "profile_master_too_big", lambda: True)
        saving.secrets = ["PROFILE_MASTER_B64", "CV_MD_B64"]
        (saving.root / "career-ops").mkdir()
        (saving.root / "career-ops" / "cv.md").write_text("# Pat", encoding="utf-8")
        return saving

    def test_the_old_copy_goes_once_the_new_setup_is_there(self, big):
        r = big.post(form=self.FORM)
        assert r.status_code == 200, r.text
        assert big.deleted == ["PROFILE_MASTER_B64"]
        assert big.after == big.written and "PROFILE_YML_B64" in big.written
        (said,) = r.json()["warnings"]
        assert "33 KB" in said and "PROFILE.md" in said and "removed" in said

    def test_with_no_old_copy_nothing_is_deleted_and_it_is_still_said(self, big):
        big.secrets = ["CV_MD_B64"]
        r = big.post(form=self.FORM)
        assert r.status_code == 200 and big.deleted == []
        (said,) = r.json()["warnings"]
        assert "PROFILE.md" in said and "removed" not in said and "again" not in said

    def test_a_profile_that_fits_deletes_nothing(self, saving):
        saving.secrets = ["PROFILE_MASTER_B64"]
        r = saving.post(form=self.FORM)
        assert r.status_code == 200 and saving.deleted == [] and r.json()["warnings"] == []

    def test_a_refused_removal_is_said(self, big):
        big.fail_on = "PROFILE_MASTER_B64"
        r = big.post(form=self.FORM)
        assert r.status_code == 502 and "refused your profile" in r.json()["detail"]
        assert "BATCH_MODEL" in big.written          # everything else was sent first

    def test_a_boards_owner_is_told_who_can_shorten_it(self, big, owner, monkeypatch, capsys):
        monkeypatch.setattr(big.server.features, "setup_gaps", lambda root, hosted: [])
        r = big.post(owner.client(), form=self.FORM)
        assert r.status_code == 200, r.text
        (said,) = r.json()["warnings"]
        assert "PROFILE.md" not in said and said.endswith("Ask whoever runs this server.")
        assert "PROFILE.md" in capsys.readouterr().out


class TestCloudSetupGuard:
    """A Save where the copy's repo already has a required secret this machine
    has no source for would replace the cloud's CV, profile or search with what
    the wizard generates from the form alone — a hosted board attached to a
    copy set up on a laptop has none of its files. Refused, before anything is
    written, until the request says to; in every mode."""

    def test_refused_before_anything_is_written(self, saving):
        saving.secrets = list(_EVERY_SETUP_SECRET)
        r = saving.post(resume=None)
        assert r.status_code == 409, r.text
        body = r.json()
        assert [i["secret"] for i in body["cloud_setup"]] == [
            "SEARCH_CONFIG_B64", "RESUME_TXT_B64", "CV_MD_B64", "PROFILE_YML_B64"]
        assert ("your job search settings, your résumé, your CV and your profile"
                in body["detail"])
        assert "this machine" in body["detail"]
        assert saving.nothing_written()

    def test_an_upload_supplies_the_resume(self, saving):
        saving.secrets = ["RESUME_TXT_B64", "CV_MD_B64"]
        r = saving.post()
        assert r.status_code == 409
        assert [i["secret"] for i in r.json()["cloud_setup"]] == ["CV_MD_B64"]
        assert saving.nothing_written()       # the upload is not stored either

    def test_a_resume_on_file_supplies_it(self, saving):
        saving.secrets = ["RESUME_TXT_B64"]
        (saving.root / "resumes").mkdir()
        (saving.root / "resumes" / "resume.txt").write_text("resume text", encoding="utf-8")
        assert saving.post(resume=None).status_code == 200

    def test_the_example_search_config_is_no_answer(self, saving):
        """setup.sh copies the example to config/search.yml before anyone
        answers a question; that copy is not the person's search."""
        saving.secrets = ["SEARCH_CONFIG_B64"]
        config = saving.root / "config"
        config.mkdir()
        (config / "search.example.yml").write_text("searches: []\n", encoding="utf-8")
        (config / "search.yml").write_text("searches: []\n", encoding="utf-8")
        r = saving.post()
        assert r.status_code == 409
        assert [i["secret"] for i in r.json()["cloud_setup"]] == ["SEARCH_CONFIG_B64"]
        (config / "search.yml").write_text("searches: [{name: mine}]\n", encoding="utf-8")
        assert saving.post().status_code == 200

    def test_the_person_can_say_replace_it(self, saving):
        saving.secrets = list(_EVERY_SETUP_SECRET)
        r = saving.post(form={"name": "Pat", "replace_cloud_setup": True})
        assert r.status_code == 200, r.text
        assert "CV_MD_B64" in saving.written
        # It answers this request; the next visit's prefill must not carry it.
        sidecar = json.loads((saving.root / ".ui-cache" / "onboarding.json").read_text())
        assert "replace_cloud_setup" not in sidecar and sidecar["name"] == "Pat"
        assert "replace_cloud_setup" not in saving.generated[0]

    def test_a_first_save_is_never_asked(self, saving):
        assert saving.post().status_code == 200

    def test_the_owner_is_asked_too(self, saving, owner, monkeypatch):
        saving.secrets = list(_EVERY_SETUP_SECRET)
        monkeypatch.setattr(saving.server.features, "setup_gaps", lambda root, hosted: [])
        r = saving.post(owner.client(), resume=None)
        assert r.status_code == 409 and "this board" in r.json()["detail"]
        assert saving.nothing_written()

    def test_a_token_that_cannot_list_secrets_writes_nothing(self, saving, monkeypatch):
        def denied():
            raise saving.server.gh.GhError(DENIED)
        monkeypatch.setattr(saving.server.gh, "list_secret_names", denied)
        r = saving.post()
        assert r.status_code == 502
        assert r.json()["detail"] == (saving.server.gh.access_problem(DENIED, about="secrets")
                                      + " Nothing was saved.")
        assert saving.nothing_written()

    def test_the_owner_is_told_whose_token_it_is(self, saving, owner, monkeypatch):
        def denied():
            raise saving.server.gh.GhError(DENIED)
        monkeypatch.setattr(saving.server.gh, "list_secret_names", denied)
        monkeypatch.setattr(saving.server.features, "setup_gaps", lambda root, hosted: [])
        r = saving.post(owner.client())
        assert r.status_code == 502
        detail = r.json()["detail"]
        assert detail.startswith("The GitHub token this board uses can't read or write")
        assert detail.endswith("Nothing was saved.") and "personal access token" not in detail
        assert saving.nothing_written()


class TestOwnerSave:
    """The Save from a hosted board's owner: what the server lacks is refused
    before anything is touched, and every failure is a sentence."""

    @pytest.fixture
    def hosted_save(self, saving, owner, monkeypatch):
        monkeypatch.setattr(saving.server.features, "setup_gaps", lambda root, hosted: [])
        saving.c = owner.client()
        return saving

    def test_the_owner_saves(self, hosted_save):
        r = hosted_save.post(hosted_save.c, form={"name": "Pat", "provider": "gemini",
                                                  "api_key": "persons-key"})
        assert r.status_code == 200, r.text
        # A key typed in the wizard is always the copy's own repository secret.
        assert "GEMINI_API_KEY" in hosted_save.written
        assert r.json()["repo"] == "pat/job-search"

    def test_what_the_server_lacks_is_refused_first(self, hosted_save, monkeypatch):
        from pipeline.app import features
        gap = features.Gap(features.NODE, features.ADMIN,
                           "This server can't save your setup yet (Node.js isn't installed). "
                           "Ask whoever runs this server.")
        monkeypatch.setattr(hosted_save.server.features, "setup_gaps",
                            lambda root, hosted: [gap] if hosted else [])
        r = hosted_save.post(hosted_save.c)
        assert r.status_code == 503 and r.json()["detail"] == gap.message
        assert hosted_save.nothing_written()

    SAVED_HERE = ("Saved on this board: your job search settings, your résumé, your CV and "
                  "your profile. ")

    def _refused(self, save, fail_on, form=None):
        save.fail_on = fail_on
        r = save.post(save.c, form=form or {"name": "Pat", "provider": "gemini",
                                            "api_key": "persons-key"})
        assert r.status_code == 502
        detail = r.json()["detail"]
        # Never a secret's name, the key, or gh's own text, to the owner.
        assert not re.search(r"[A-Z_]{2,}_(?:B64|KEY|PROVIDER|MODEL|TIER)\b", detail), detail
        assert "persons-key" not in detail and "personal access token" not in detail
        return detail

    def test_a_refusal_of_the_first_secret_keeps_the_old_setup(self, hosted_save):
        detail = self._refused(hosted_save, "SEARCH_CONFIG_B64")
        assert detail == (self.SAVED_HERE + "GitHub refused the update, so your copy's daily "
                          "cloud run keeps its old setup until a Save succeeds. "
                          + hosted_save.server.gh.access_problem(DENIED, hosted=True,
                                                                 about="secrets"))
        assert hosted_save.written == []

    def test_a_refusal_after_the_setup_says_the_cloud_has_it(self, hosted_save):
        """GitHub took every setup secret and then refused the key: the daily
        runs on the new setup, which the sentence says rather than "keeps its
        old setup"."""
        detail = self._refused(hosted_save, "GEMINI_API_KEY")
        assert detail.startswith(
            self.SAVED_HERE + "GitHub took your job search settings, your résumé, your CV and "
            "your profile but refused your AI key, and nothing after that was sent, so your "
            "copy's daily cloud run uses what GitHub took, with the rest of its old setup, "
            "until a Save succeeds. ")
        assert "keeps its old setup" not in detail
        assert detail.endswith(hosted_save.server.gh.access_problem(DENIED, hosted=True,
                                                                    about="secrets"))

    def test_a_token_without_variables_is_said_as_that(self, hosted_save):
        """A token allowed Secrets but not Variables writes every secret and is
        refused at the first variable: the sentence names the variables."""
        detail = self._refused(hosted_save, "BATCH_PROVIDER")
        assert "GitHub took your job search settings, your résumé, your CV, your profile and " \
               "your AI key but refused your AI provider and model" in detail
        assert detail.endswith(hosted_save.server.gh.access_problem(DENIED, hosted=True,
                                                                    about="variables"))
        assert "secrets and variables" not in detail

    def test_a_group_partly_taken_is_said_as_refused(self, hosted_save):
        detail = self._refused(hosted_save, "BATCH_MODEL",
                               form={"name": "Pat", "provider": "gemini",
                                     "api_key": "persons-key", "batch_model": "gemini-x"})
        assert "your AI key but refused your AI provider and model," in detail
        assert detail.count("your AI provider and model") == 1

    def test_the_names_go_to_the_log(self, hosted_save, capsys):
        self._refused(hosted_save, "GEMINI_API_KEY")
        out = capsys.readouterr().out
        assert ("[onboard] GitHub refused GEMINI_API_KEY after taking SEARCH_CONFIG_B64, "
                "RESUME_TXT_B64, CV_MD_B64, PROFILE_YML_B64") in out

    def test_locally_the_same_sentence_names_this_machine(self, saving):
        saving.fail_on = "BATCH_PROVIDER"
        r = saving.post(form={"name": "Pat", "provider": "gemini", "api_key": "persons-key"})
        assert r.status_code == 502
        detail = r.json()["detail"]
        assert detail.startswith("Saved on this machine: ")
        assert detail.endswith(saving.server.gh.access_problem(DENIED, about="variables"))

    PDF_FAILED = ("No upload PDF could be rendered from your Markdown résumé (LibreOffice "
                  "was not found), so the browser agent has no résumé file to attach to an "
                  "application. Install LibreOffice (the next Save or handoff renders it), or "
                  "put a PDF or DOCX of your résumé beside it as resumes/resume.pdf.")

    def test_what_the_owner_cannot_act_on_is_the_admins(self, hosted_save, monkeypatch,
                                                         capsys):
        """A Save that worked can carry a warning written for whoever is at
        the machine: install LibreOffice, put a file under resumes/, the
        browser agent, a path on the server. The owner has none of those, so
        each is a sentence that ends with who can, and the log keeps the
        original."""
        from pipeline import handoff, resume_markdown

        def unwritable(*a, **k):
            raise PermissionError(13, "Permission denied", "/srv/boards/pat/output/handoff")
        monkeypatch.setattr(resume_markdown, "ensure_base_pdf",
                            lambda root, path, **k: self.PDF_FAILED)
        monkeypatch.setattr(handoff, "bootstrap_handoff_dir", unwritable)
        r = hosted_save.post(hosted_save.c, resume=("resume.md", b"# Pat\n"))
        assert r.status_code == 200, r.text
        warnings = r.json()["warnings"]
        assert warnings == [
            "Your résumé is saved, but this board couldn't make a PDF copy of it. Ask whoever "
            "runs this server.",
            "Your setup is saved, but this board couldn't refresh the profile it keeps for its "
            "AI features. Ask whoever runs this server."]
        out = capsys.readouterr().out
        assert self.PDF_FAILED in out and "/srv/boards/pat/output/handoff" in out

    def test_locally_the_warnings_are_the_machines(self, saving, monkeypatch):
        from pipeline import resume_markdown
        monkeypatch.setattr(resume_markdown, "ensure_base_pdf",
                            lambda root, path, **k: self.PDF_FAILED)
        r = saving.post(resume=("resume.md", b"# Pat\n"))
        assert r.status_code == 200 and r.json()["warnings"] == [self.PDF_FAILED]

    def test_what_the_generator_says_about_the_cv(self, hosted_save, monkeypatch, capsys):
        """The owner's own résumé, so said as it is, and never logged: it can
        quote a line of it."""
        said = "No work experience heading was found in your résumé."
        monkeypatch.setattr(hosted_save.server.onboard, "run_generation",
                            lambda *a, **k: {"ok": True, "warnings": [said]})
        r = hosted_save.post(hosted_save.c)
        assert r.status_code == 200 and r.json()["warnings"] == [said], r.text
        assert said not in capsys.readouterr().out

    def test_a_generator_failure_is_a_sentence(self, hosted_save, capsys):
        hosted_save.generate_error = "profile generation failed: TypeError at /srv/x.mjs:12"
        r = hosted_save.post(hosted_save.c)
        assert r.status_code == 500
        assert "/srv/x.mjs" not in r.json()["detail"]
        assert "ask whoever runs this server" in r.json()["detail"]
        assert "/srv/x.mjs" in capsys.readouterr().out          # for the admin

    def test_a_locally_failed_generator_keeps_its_own_text(self, saving):
        saving.generate_error = "node not found."
        r = saving.post()
        assert r.status_code == 500 and r.json()["detail"] == "node not found."

    def test_a_save_that_worked_is_never_a_500_for_the_repos_name(self, saving, monkeypatch):
        def offline():
            raise saving.server.gh.GhError("offline")
        monkeypatch.setattr(saving.server.gh, "current_repo", offline)
        r = saving.post()
        assert r.status_code == 200 and r.json()["repo"] == ""


class TestUploadCaps:
    """A résumé upload is capped below the hosted proxy's own limit, so the
    person meets a sentence rather than the proxy's HTML page."""

    def test_parse_resume_refuses_an_oversized_upload(self, client, monkeypatch):
        from pipeline.app import server
        monkeypatch.setattr(server.onboard, "RESUME_UPLOAD_MAX_BYTES", 64)
        monkeypatch.setattr(server.onboard, "extract_resume_text",
                            lambda *a: pytest.fail("extracted an oversized upload"))
        r = client.post("/api/onboard/parse-resume?filename=resume.pdf", content=b"x" * 65)
        assert r.status_code == 413 and r.json()["detail"].startswith("That file is over")

    def test_a_declared_length_past_the_cap_is_refused_before_a_byte_is_read(self):
        """The counter in the read loop would refuse the same body after reading
        it; the declared length refuses it without reading any."""
        import asyncio
        from fastapi import HTTPException
        from pipeline.app import server

        class Request:
            headers = {"content-length": "65"}

            async def stream(self):
                raise AssertionError("read the body of an upload declared too big")
                yield b""                         # pragma: no cover

        too_big = HTTPException(status_code=413, detail="too big")
        with pytest.raises(HTTPException) as e:
            asyncio.run(server._read_capped_body(Request(), 64, too_big))
        assert e.value is too_big

    def test_parse_resume_refuses_as_it_arrives(self, client, monkeypatch):
        """With no declared length (a chunked body), counted as it streams."""
        from pipeline.app import server
        monkeypatch.setattr(server.onboard, "RESUME_UPLOAD_MAX_BYTES", 64)
        monkeypatch.setattr(server.onboard, "extract_resume_text",
                            lambda *a: pytest.fail("extracted an oversized upload"))
        r = client.post("/api/onboard/parse-resume?filename=resume.pdf",
                        content=iter([b"x" * 40, b"x" * 40]))
        assert r.status_code == 413

    def test_parse_resume_refuses_an_unknown_format_before_reading(self, client, monkeypatch):
        from pipeline.app import server
        monkeypatch.setattr(server, "_read_capped_body",
                            lambda *a: pytest.fail("read the body of an unsupported file"))
        r = client.post("/api/onboard/parse-resume?filename=resume.exe", content=b"MZ")
        assert r.status_code == 400 and "Unsupported" in r.json()["detail"]

    def test_the_save_refuses_an_oversized_resume_writing_nothing(self, saving, monkeypatch):
        monkeypatch.setattr(saving.server.onboard, "RESUME_UPLOAD_MAX_BYTES", 64)
        r = saving.post(resume=("resume.pdf", b"x" * 65))
        assert r.status_code == 413 and saving.nothing_written()

    @pytest.mark.parametrize("route, filename, body", [
        ("parse-resume", "bad.docx", b"not a zip at all"),
        ("parse-resume", "bad.pdf", b"%PDF-1.4 but nothing after it"),
        ("extract-text", "bad.docx", b"not a zip at all"),
        ("extract-text", "bad.odt", b"not a zip at all"),
    ])
    def test_a_file_that_cannot_be_read_is_a_sentence(self, owner, route, filename, body,
                                                      capsys):
        """A damaged or password-protected document is an ordinary upload, and
        the libraries' own errors name the temp file it was opened from on the
        server's disk: the person is told the likely causes, the log the rest."""
        pytest.importorskip({".docx": "docx", ".pdf": "pdfplumber", ".odt": "odf"}[
            Path(filename).suffix])
        r = owner.client().post(f"/api/onboard/{route}?filename={filename}", content=body)
        assert r.status_code == 400, r.text
        detail = r.json()["detail"]
        assert detail.startswith("Couldn't read ") and "damaged or password-protected" in detail
        assert "/" not in detail and "tmp" not in detail
        assert "[onboard] could not read" in capsys.readouterr().out

    def test_the_page_is_told_the_caps(self, client):
        from pipeline.app import server
        caps = client.get("/api/onboard/load-config").json()["upload_max_bytes"]
        assert caps == {"resume": server.onboard.RESUME_UPLOAD_MAX_BYTES,
                        "guidance": server.onboard.GUIDANCE_IMPORT_MAX_BYTES}


class TestWorkSlot:
    """One AI task at a time per board, in every mode: an Add-Job and a Setup
    Save refuse each other with a sentence naming the one running, and
    neither stops a Refresh or a Push."""

    def test_a_save_is_refused_while_a_job_is_evaluated(self, saving):
        server = saving.server
        server._claim_add_job("job-1")
        try:
            r = saving.post()
            assert r.status_code == 409 and r.json()["detail"] == server._WORK_BUSY["add_job"]
            assert saving.nothing_written()
        finally:
            server._release_add_job("job-1")
        assert server._work_running is None

    def test_an_add_job_is_refused_while_a_save_runs(self, saving, adding):
        """A Save really in flight, held at the generator; an Add-Job asked
        for meanwhile is refused, a Refresh is not, and once it ends both
        slots are free."""
        import threading
        import time
        server = saving.server
        saving.gate = threading.Event()
        answers = []
        saver = threading.Thread(target=lambda: answers.append(saving.post()))
        saver.start()
        try:
            deadline = time.monotonic() + 10
            while server._work_running is None or not saving.generated:
                assert time.monotonic() < deadline, "the Save never took the slot"
                time.sleep(0.01)
            assert server._work_running[0] == "setup"
            r = adding.start()
            assert r.status_code == 409 and r.json()["detail"] == server._WORK_BUSY["setup"]
            assert adding.calls == []
        finally:
            saving.gate.set()
            saver.join(10)
        assert answers and answers[0].status_code == 200, answers
        assert server._work_running is None and server._add_job_running is None
        assert adding.run()["status"] == "done"

    def test_a_failed_save_frees_the_slot(self, saving):
        saving.generate_error = "boom"
        assert saving.post().status_code == 500
        assert saving.server._work_running is None

    def test_refresh_and_push_do_not_ask(self, client, monkeypatch):
        from pipeline.app import server
        monkeypatch.setattr(server, "_work_running", ("setup", "running-save"))
        monkeypatch.setattr(state_sync, "refresh", lambda co, **kw: {"pulled": True})
        monkeypatch.setattr(state_sync, "push_pending", lambda co: {"pushed": 0})
        assert client.post("/api/refresh").status_code == 200
        assert client.post("/api/push-status").status_code == 200

    def test_every_kind_has_a_sentence(self):
        from pipeline.app import server
        assert set(server._WORK_BUSY) == {"add_job", "setup", "kit", "prep", "application"}
        assert all(s.endswith("try again when it finishes.") for s in server._WORK_BUSY.values())


class TestSpendLine:
    """One journal line per spending task — mode, feature, provider, model and
    the requests sent — and never a key, a name or the candidate's text. The
    real caller builder runs, with only the provider's own client stood in,
    so the count is of requests sent, wherever they go out."""

    @pytest.fixture
    def provider(self, adding, monkeypatch):
        """The models the provider answers as (`h.answers[model]`: a reply, or
        an exception raised), and every request sent (`h.sent`)."""
        from types import SimpleNamespace
        from pipeline import batch_evaluate
        h = SimpleNamespace(answers={}, sent=[])

        def single(provider_name, model, **_):
            def call(system, user):
                h.sent.append(model)
                answer = h.answers.get(model, ADD_JOB_ANSWER)
                if isinstance(answer, BaseException):
                    raise answer
                return answer
            return call
        monkeypatch.setattr(batch_evaluate, "_build_single_caller", single)
        monkeypatch.setattr(adding.server, "_build_caller", batch_evaluate._build_caller)
        monkeypatch.setattr(adding.server, "_call_with_retry",
                            lambda caller, system, user: caller(system, user))
        return h

    @staticmethod
    def _lines(capsys):
        return [l for l in capsys.readouterr().out.splitlines() if l.startswith("[spend]")]

    def test_an_evaluation_prints_one(self, adding, provider, capsys):
        assert adding.run()["status"] == "done"
        lines = self._lines(capsys)
        assert lines == [f"[spend] mode=local feature=add_job provider=anthropic "
                         f"model={adding.server.PROVIDER_DEFAULTS['anthropic']} calls=1"]
        assert "test-key" not in lines[0]

    def test_retries_are_counted(self, adding, provider, monkeypatch, capsys):
        def twice(caller, system, user):
            caller(system, user)
            return caller(system, user)
        monkeypatch.setattr(adding.server, "_call_with_retry", twice)
        adding.run()
        assert "calls=2" in capsys.readouterr().out

    def test_a_failover_chain_counts_each_request(self, adding, provider, monkeypatch, capsys):
        """A cut-off answer from the lead is billed and fails over inside the
        one call into the chain: two requests went out, and two are counted."""
        from pipeline._batch_common import IncompleteResponse
        monkeypatch.setenv("BATCH_MODEL", "lead,sibling")
        provider.answers["lead"] = IncompleteResponse(
            "anthropic returned empty content (stop_reason=max_tokens)")
        assert adding.run()["status"] == "done"
        assert provider.sent == ["lead", "sibling"]
        assert self._lines(capsys) == ["[spend] mode=local feature=add_job provider=anthropic "
                                       "model=lead,sibling calls=2"]

    def test_an_owners_evaluation_says_so(self, owner, adding, provider, monkeypatch, capsys):
        server = owner.module
        _ready_to_evaluate(server, monkeypatch, hosted=True)
        monkeypatch.setattr(server, "_detect_provider", lambda *a, **k: "anthropic")
        monkeypatch.setattr(server.net_guard, "check_url", lambda url: None)
        assert adding.run(owner.client())["status"] == "done"
        assert self._lines(capsys) == [
            f"[spend] mode=owner feature=add_job provider=anthropic "
            f"model={server.PROVIDER_DEFAULTS['anthropic']} calls=1"]

    def test_the_setup_digest_prints_one(self, client, tmp_path, monkeypatch, capsys):
        from pipeline import article_digest, batch_evaluate
        from pipeline.app import server
        monkeypatch.setattr(server, "ROOT", tmp_path)
        monkeypatch.setattr(batch_evaluate, "_build_single_caller",
                            lambda provider, model, **_: lambda system, user: "# Digest\n")
        server._maybe_generate_article_digest(
            {"batch_model": "gemma-x"}, "Pat Doe — résumé text", "gemini", "persons-key",
            owner=True)
        out = capsys.readouterr().out
        assert "[spend] mode=owner feature=setup_digest provider=gemini model=gemma-x calls=1" in out
        assert "persons-key" not in out and "Pat Doe" not in out

    @pytest.mark.parametrize("model", [
        "gemma-x\n[spend] mode=owner feature=add_job provider=anthropic model=x calls=999",
        "gemma-x\tcalls=999",
        "AIzaSy-persons-key",                     # the key itself, pasted in the model box
        "x" * 121,
    ])
    def test_a_typed_model_cannot_forge_a_line_or_print_a_key(self, client, tmp_path,
                                                             monkeypatch, capsys, model):
        """The digest's model is the Save's `batch_model`, which the person
        typed: printed only when it is shaped like a model id and holds no key."""
        from pipeline import batch_evaluate
        from pipeline.app import server
        monkeypatch.setattr(server, "ROOT", tmp_path)
        monkeypatch.setattr(batch_evaluate, "_build_single_caller",
                            lambda provider, model, **_: lambda system, user: "# Digest\n")
        server._maybe_generate_article_digest(
            {"batch_model": model}, "résumé text", "gemini", "AIzaSy-persons-key", owner=True)
        out = capsys.readouterr().out
        assert out.count("[spend]") == 1
        assert ("[spend] mode=owner feature=setup_digest provider=gemini model=custom calls=1"
                in out.splitlines())
        assert "persons-key" not in out and "999" not in out

    def test_a_model_id_is_printed_as_it_is(self):
        from pipeline.app import server
        for model in ("gemini-2.5-flash,gemma-4-26b-a4b-it", "claude-haiku-5-5",
                      "meta-llama/Llama-3.3-70B-Instruct", "qwen2.5:32b"):
            assert server._spend_id(model, ()) == model

    def test_no_call_no_line(self, client, tmp_path, monkeypatch, capsys):
        from pipeline import article_digest
        from pipeline.app import server
        monkeypatch.setattr(server, "ROOT", tmp_path)
        monkeypatch.setattr(article_digest, "_build_caller", lambda *a, **k: None)
        server._maybe_generate_article_digest({}, "", "gemini", "persons-key")
        assert "[spend]" not in capsys.readouterr().out


class TestOwnerDotenvAtImport:
    """The server loads .env through the one loader `hosted check` reads by
    (pipeline.hosted.load_board_dotenv), before which it notes every name the
    deployment's own environment carried."""

    def test_the_owner_name_is_one_name(self):
        from pipeline import hosted
        from pipeline.app import server
        assert server.UI_REMOTE_OWNER_ENV == hosted.OWNER_ENV

    def test_the_loader_runs_at_import_and_its_passed_over_names_are_logged(
            self, monkeypatch, capsys):
        from pipeline import hosted
        from pipeline.app import server
        seen = []
        # Restored to "unset" by monkeypatch, whatever the stand-in writes.
        monkeypatch.setenv("MILLHAND_TEST_FROM_DOTENV", "x")
        monkeypatch.delenv("MILLHAND_TEST_FROM_DOTENV")

        def loader(root):
            seen.append(root)
            os.environ["MILLHAND_TEST_FROM_DOTENV"] = "1"
            return ["GH_BIN", "NODE_OPTIONS"]
        real = hosted.load_board_dotenv
        monkeypatch.setattr(hosted, "load_board_dotenv", loader)
        try:
            importlib.reload(server)
            assert seen == [server.ROOT]
            out = capsys.readouterr().out
            assert "[ui] Owner mode: ignored GH_BIN, NODE_OPTIONS from .env" in out
            # Taken before the load: a name .env supplied is not the deployment's.
            assert "MILLHAND_TEST_FROM_DOTENV" not in server._ENV_BEFORE_DOTENV
            assert "PATH" in server._ENV_BEFORE_DOTENV
        finally:
            monkeypatch.setattr(hosted, "load_board_dotenv", real)
            importlib.reload(server)


# ── Apply kit ───────────────────────────────────────────────────────────────

KIT_URL = "https://www.linkedin.com/jobs/view/101"
KIT_TRACKER = (
    "# Applications Tracker\n"
    "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
    "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
    f"| 1 | 2026-12-01 | Acme | Eng | 4.2/5 | Evaluated | ❌ | [001](reports/001-acme.md) | {KIT_URL} — strong |\n"
    "| 2 | 2026-12-01 | Acme | Data Eng | 4.5/5 | Evaluated | ❌ | [002](reports/002-acme.md) | "
    "https://www.linkedin.com/jobs/view/102 — good |\n"
    "| 3 | 2026-12-01 | Globex | Dev | 4.0/5 | Evaluated | ❌ | [003](reports/003-globex.md) | no link |\n"
)
KIT_ROW = {"num": "1", "company": "Acme", "role": "Eng", "url": KIT_URL}
KIT_PROFILE = ("# Pat Doe\n\n## Standing answers\n- **Work authorization:** US citizen\n"
               "- **Compensation target:** $90,000\n")


def _kit_query(row=None):
    from urllib.parse import urlencode
    row = dict(KIT_ROW if row is None else row)
    return f"/api/kit/{row.pop('num')}?{urlencode(row)}"


@pytest.fixture
def kitting(client, tmp_path, monkeypatch):
    """A copy whose tracker rows name postings, with every outside thing a
    kit build reaches stood in: the résumé build, both callers and the fetch.
    ROOT (where the person's résumé is) and the handoff folder are on tmp.
    `h.gate`, when set, holds the résumé build until it is opened; `h.calls`
    is each request either caller sent; `h.start` posts a build and
    `h.run` waits for it as the page does."""
    import threading
    from types import SimpleNamespace
    from pipeline import (batch_evaluate, cover_letters, resume_build, resume_content,
                          resume_tailor)
    from pipeline.app import server
    co = server._career_ops_local()
    (co / "data" / "applications.md").write_text(KIT_TRACKER, encoding="utf-8")
    (co / "cv.md").write_text("# Pat Doe\n\nAnalyst.", encoding="utf-8")
    (co / "config").mkdir(exist_ok=True)
    (co / "config" / "profile.yml").write_text('candidate:\n  full_name: "Pat Doe"\n',
                                               encoding="utf-8")
    root = tmp_path / "root"
    (root / "resumes").mkdir(parents=True, exist_ok=True)
    (root / "resumes" / "resume.pdf").write_bytes(b"%PDF-1.4 base")
    monkeypatch.setattr(server, "ROOT", root)
    monkeypatch.delenv("RESUME_PATH", raising=False)
    out = tmp_path / "handoff"
    out.mkdir()
    (out / "PROFILE.md").write_text(KIT_PROFILE, encoding="utf-8")
    monkeypatch.setenv("HANDOFF_OUT_DIR", str(out))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(batch_evaluate, "provider_sdk_missing", lambda provider: None)
    monkeypatch.setattr(resume_content, "render_tools_missing", lambda: "")
    h = SimpleNamespace(server=server, co=co, root=root, client=client, calls=[], fetches=[],
                        gate=None)

    def build(profile_md, jd, out_dir, *, caller=None, **kw):
        caller("system", "user")
        if h.gate is not None:
            assert h.gate.wait(10), "the test never opened the gate"
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        pdf = Path(out_dir) / ".fit-test.pdf"
        pdf.write_bytes(b"%PDF-1.4 tailored")
        return resume_build.BuildResult(pdf=pdf, scale=1.0, fit=None), ""
    monkeypatch.setattr(resume_content, "_build", build)

    def make(answer):
        def resolve(provider, model, *, on_request=None):
            def call(system, user):
                on_request()
                h.calls.append(user)
                return '{"answers": []}' if "=== CANDIDATE PROFILE ===" in user else answer
            return call
        return resolve
    monkeypatch.setattr(resume_tailor, "_resolve_caller", make("{}"))
    monkeypatch.setattr(cover_letters, "_resolve_caller", make("Dear Acme,\n\nPat Doe"))

    def fetch(url, timeout=8, *, public_only=False):
        h.fetches.append(public_only)
        return "uncertain", "offline", ""
    monkeypatch.setattr("pipeline.screen.fetch_and_classify", fetch)
    h.Event = threading.Event

    def start(c=None, **body):
        return (c or client).post("/api/kit/build", json={**KIT_ROW, **body})

    def wait(c, task_id, timeout=10.0):
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            r = (c or client).get(f"/api/tasks/{task_id}")
            assert r.status_code == 200, r.text
            if r.json()["status"] != "pending":
                return r.json()
            time.sleep(0.01)
        raise AssertionError(f"kit build {task_id} never finished")

    def run(c=None, **body):
        r = start(c, **body)
        assert r.status_code == 200, r.text
        return wait(c, r.json()["task_id"])

    def build_here():
        """Build row 1's kit without a request (LAN mode refuses an
        unsigned local client); its kit key."""
        from pipeline import apply_kit, kit_files
        from pipeline.app import data
        row = data.target_row(data.load_jobs(co)["rows"], "1", "Acme", "Eng", KIT_URL)
        apply_kit.build(co, root, row)
        return kit_files.kit_key(KIT_URL, "Eng")

    h.start, h.wait, h.run, h.build_here = start, wait, run, build_here
    return h


class TestApplyKit:
    """One row's apply kit, built on the server: a POST that starts it and
    answers its task id, the task poll, the kit's state, and its files by kit
    key. Everything the person reads is the owner's and the machine's only."""

    def test_a_build_runs_and_the_kit_reads_back(self, kitting, capsys):
        task = kitting.run()
        assert task["status"] == "done" and task["kind"] == "kit"
        assert task["steps"][0] == "Reading your profile" and task["steps"][-1] == "Saving the kit"
        assert task["result"]["resume"] == "tailored" and task["result"]["cover"] == "ready"
        assert isinstance(task["elapsed"], float)
        state = kitting.client.get(_kit_query()).json()
        assert state["resume"]["state"] == "tailored" and state["cover"]["state"] == "ready"
        assert state["answers"][0] == {"label": "Work authorization", "value": "US citizen"}
        assert state["building"] is None and state["feature"]["available"] is True
        lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("[spend]")]
        assert lines == [f"[spend] mode=local feature=kit provider=gemini "
                         f"model={kitting.server.PROVIDER_DEFAULTS['gemini']} calls={n}" for n in (1, 2)]

    def test_the_poll_says_nothing_personal(self, kitting):
        task = kitting.run()
        assert set(task) == {"kind", "status", "steps", "elapsed", "result"}
        assert "Pat Doe" not in json.dumps(task) and "90,000" not in json.dumps(task)

    def test_a_tab_open_across_a_refresh_is_told_to_reload(self, kitting):
        r = kitting.start(company="Initech")
        assert r.status_code == 409 and "has been reloaded" in r.json()["detail"]
        r = kitting.client.get(_kit_query({**KIT_ROW, "role": "Director"}))
        assert r.status_code == 409 and "open the kit again" in r.json()["detail"]
        assert kitting.calls == []

    def test_a_row_with_no_posting_link_is_a_400(self, kitting):
        row = {"num": "3", "company": "Globex", "role": "Dev", "url": ""}
        assert kitting.client.post("/api/kit/build", json=row).status_code == 400
        assert kitting.client.get(_kit_query(row)).status_code == 400

    def test_readiness_is_features_answer(self, kitting, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        from pipeline.app import features
        r = kitting.start()
        assert r.status_code == 503
        assert r.json()["detail"] == features.first_blocker(
            features.kit_gaps(kitting.co, hosted=False)).message
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        (kitting.co / "cv.md").unlink()
        (kitting.co / "config" / "profile.yml").unlink()
        assert kitting.start().status_code == 409
        assert kitting.calls == []

    def test_a_gap_refuses_only_a_build_that_would_spend(self, kitting, monkeypatch, capsys):
        """A board that lost its key could no longer reach a kit already built:
        the build that would spend nothing was refused with "no AI key", and
        so the page disabled the button. Now the kit reads as it stands, a
        build with nothing to make runs, and only one that would call the AI
        is refused."""
        kitting.run()
        kitting.calls.clear()
        capsys.readouterr()
        monkeypatch.delenv("GEMINI_API_KEY")
        state = kitting.client.get(_kit_query()).json()
        assert state["feature"]["available"] is False
        assert state["resume"]["state"] == "tailored" and state["cover"]["state"] == "ready"
        task = kitting.run()                                  # every part current
        assert task["status"] == "done" and task["result"]["built"] is True
        assert kitting.calls == []
        assert "[spend]" not in capsys.readouterr().out
        from pipeline.app import features
        blocker = features.first_blocker(features.kit_gaps(kitting.co, hosted=False))
        for force in ({"force_cover": True}, {"force_resume": True}):
            r = kitting.start(**force)
            assert r.status_code == 503 and r.json()["detail"] == blocker.message, force
        assert kitting.calls == []

    def test_a_held_back_role_builds_without_a_key(self, kitting, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        monkeypatch.setenv("APPLY_TAILOR_MIN_SCORE", "4.5")      # row 1 scored 4.2
        task = kitting.run()
        assert task["status"] == "done" and task["result"]["resume"] == "untailored"
        assert kitting.calls == []
        assert kitting.start(tailor_below_line=True).status_code == 503

    def test_with_no_profile_a_free_build_stops_at_its_first_step(self, kitting, monkeypatch):
        """apply_kit.build's no-profile path, which the route's refusal used to
        make unreachable: the kit saves nothing and says Setup's sentence."""
        from pipeline.app import features
        monkeypatch.setenv("APPLY_TAILOR_MIN_SCORE", "4.5")
        (kitting.co / "cv.md").unlink()
        (kitting.co / "config" / "profile.yml").unlink()
        task = kitting.run()
        assert task["status"] == "done" and task["result"]["built"] is False
        assert task["result"]["notes"] == [features.profile_gap(kitting.co, hosted=False).message]
        assert task["steps"] == ["Reading your profile"]
        assert kitting.client.get(_kit_query()).json()["built"] is False

    def test_a_local_run_and_a_kit_do_not_refuse_each_other(self, kitting, monkeypatch):
        """A kit mints no report or tracker number, and Run local renders
        nothing (it never passes --handoff), so neither waits for the other.
        The kit used to be refused for an hour-long run "because both make
        résumé PDFs with the same LibreOffice", which Run local never does."""
        server = kitting.server
        monkeypatch.setattr(server.local_run, "is_running", lambda: True)
        assert kitting.run()["status"] == "done"
        started = []
        monkeypatch.setattr(server.local_run, "is_running", lambda: False)
        monkeypatch.setattr(server.local_run, "start",
                            lambda opts: started.append(opts) or {"running": True})
        kitting.gate = kitting.Event()
        task = kitting.start(force_resume=True)
        try:
            assert kitting.client.post("/api/run-local", json={}).status_code == 200
            assert len(started) == 1
        finally:
            kitting.gate.set()
        assert kitting.wait(None, task.json()["task_id"])["status"] == "done"

    def test_two_openings_on_one_careers_page_are_two_builds(self, kitting):
        """Keyed by the link alone, the second opening's Build was answered
        with the first one's running build, and its page then reported a kit
        nothing had built for it. Now the second is a kit of its own, refused
        by the one work slot like any other while the first runs."""
        page = "https://careers.acme.example/jobs"
        tracker = KIT_TRACKER.replace(f"{KIT_URL} — strong", f"{page} — strong").replace(
            "https://www.linkedin.com/jobs/view/102 — good", f"{page}/ — good")
        (kitting.co / "data" / "applications.md").write_text(tracker, encoding="utf-8")
        a = {"num": "1", "company": "Acme", "role": "Eng", "url": page}
        b = {"num": "2", "company": "Acme", "role": "Data Eng", "url": page + "/"}
        kitting.gate = kitting.Event()
        first = kitting.start(**a)
        try:
            second = kitting.start(**b, tailor_below_line=True)
            assert second.status_code == 409
            assert second.json()["detail"] == kitting.server._WORK_BUSY["kit"]
            assert kitting.client.get(_kit_query(b)).json()["building"] is None
            assert kitting.client.get(_kit_query(a)).json()["building"] == first.json()["task_id"]
        finally:
            kitting.gate.set()
        assert kitting.wait(None, first.json()["task_id"])["status"] == "done"
        # The first opening's record is not the second's.
        state_b = kitting.client.get(_kit_query(b)).json()
        assert state_b["built"] is False and state_b["key"] != kitting.client.get(
            _kit_query(a)).json()["key"]
        assert kitting.run(**b)["status"] == "done"
        assert kitting.client.get(_kit_query(b)).json()["cover"]["state"] == "ready"

    def test_the_kit_is_never_cached(self, kitting):
        """It carries the whole letter and the pay and work-authorization
        answers, as the files the file route never lets a browser cache do."""
        kitting.run()
        r = kitting.client.get(_kit_query())
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert r.json()["cover"]["text"] and r.json()["answers"]

    def test_a_skip_lifted_on_the_board_is_not_held_back(self, kitting):
        """The kit reads the row as the board shows it (`overlaid`): a Skip the
        person has lifted with a drag, not yet Pushed, is no longer held back,
        and a status set and not yet Pushed is the one it reports."""
        tracker = KIT_TRACKER.replace(f"{KIT_URL} — strong", f"{KIT_URL} — strong — Decision: Skip")
        (kitting.co / "data" / "applications.md").write_text(tracker, encoding="utf-8")
        state = kitting.client.get(_kit_query()).json()
        assert state["skip_decided"] is True and state["tailor_anyway"] is True   # the control
        assert kitting.client.post("/api/status", json={**KIT_ROW, "status": "Evaluated"}
                                   ).status_code == 200
        state = kitting.client.get(_kit_query()).json()
        assert state["skip_decided"] is False and state["tailor_anyway"] is False
        assert state["line_note"] == ""
        task = kitting.run()
        assert task["result"]["resume"] == "tailored" and task["result"]["cover"] == "ready"
        assert len(kitting.calls) == 3     # résumé, letter and answers, no Tailor anyway sent
        assert kitting.client.post("/api/status", json={**KIT_ROW, "status": "Applied"}
                                   ).status_code == 200
        assert kitting.client.get(_kit_query()).json()["status"] == "Applied"

    def test_the_same_kit_building_is_that_build(self, kitting):
        kitting.gate = kitting.Event()
        first = kitting.start()
        try:
            second = kitting.start(force_resume=True)
            assert second.status_code == 200
            assert second.json()["task_id"] == first.json()["task_id"]
            state = kitting.client.get(_kit_query()).json()
            assert state["building"] == first.json()["task_id"]     # a reload finds it again
            other = kitting.start(**{"num": "2", "role": "Data Eng",
                                     "url": "https://www.linkedin.com/jobs/view/102"})
            assert other.status_code == 409
            assert other.json()["detail"] == kitting.server._WORK_BUSY["kit"]
        finally:
            kitting.gate.set()
        assert kitting.wait(None, first.json()["task_id"])["status"] == "done"
        assert kitting.server._work_running is None

    def test_an_add_job_is_refused_while_a_kit_builds_and_the_reverse(self, kitting, adding):
        server = kitting.server
        kitting.gate = kitting.Event()
        started = kitting.start()
        try:
            r = adding.start()
            assert r.status_code == 409 and r.json()["detail"] == server._WORK_BUSY["kit"]
        finally:
            kitting.gate.set()
        kitting.wait(None, started.json()["task_id"])
        server._claim_add_job("job-1")
        try:
            r = kitting.start()
            assert r.status_code == 409 and r.json()["detail"] == server._WORK_BUSY["add_job"]
        finally:
            server._release_add_job("job-1")

    def test_a_save_is_refused_while_a_kit_builds(self, saving, kitting):
        kitting.gate = kitting.Event()
        started = kitting.start()
        try:
            r = saving.post()
            assert r.status_code == 409 and r.json()["detail"] == kitting.server._WORK_BUSY["kit"]
        finally:
            kitting.gate.set()
        kitting.wait(None, started.json()["task_id"])

    def test_a_kit_is_refused_while_a_save_runs(self, kitting, monkeypatch):
        server = kitting.server
        monkeypatch.setattr(server, "_work_running", ("setup", "running-save"))
        r = kitting.start()
        assert r.status_code == 409 and r.json()["detail"] == server._WORK_BUSY["setup"]

    def test_refresh_and_push_do_not_wait_for_a_kit(self, kitting, monkeypatch):
        monkeypatch.setattr(kitting.server, "_work_running", ("kit", "building"))
        monkeypatch.setattr(state_sync, "refresh", lambda co, **kw: {"pulled": True})
        monkeypatch.setattr(state_sync, "push_pending", lambda co: {"pushed": 0})
        assert kitting.client.post("/api/refresh").status_code == 200
        assert kitting.client.post("/api/push-status").status_code == 200

    def test_a_crashed_build_frees_the_slot_and_says_so(self, kitting, monkeypatch):
        def boom(*a, **k):
            raise KeyError("unexpected")
        monkeypatch.setattr(kitting.server.apply_kit, "build", boom)
        task = kitting.run()
        assert task["status"] == "error" and "KeyError" in task["error"]
        assert kitting.server._work_running is None

    def test_an_unknown_task_is_a_404(self, kitting):
        assert kitting.client.get("/api/tasks/nope").status_code == 404

    def test_the_owner_builds_and_reads_their_kit(self, owner, kitting, capsys):
        c = owner.client()
        task = kitting.run(c)
        assert task["status"] == "done"
        assert kitting.fetches == [True]                     # a hosted fetch goes through net_guard
        state = c.get(_kit_query()).json()
        assert state["resume"]["state"] == "tailored"
        for url in (state["resume"]["url"], state["cover"]["url"]):
            assert c.get(url).status_code == 200
        assert "[spend] mode=owner feature=kit" in capsys.readouterr().out

    def test_an_owners_failure_is_a_sentence(self, owner, kitting, monkeypatch, capsys):
        def boom(*a, **k):
            raise RuntimeError("Traceback: /var/lib/millhand/secret path")
        monkeypatch.setattr(kitting.server.apply_kit, "build", boom)
        task = kitting.run(owner.client())
        assert task["error"] == kitting.server._OWNER_KIT_CRASHED
        assert "secret path" in capsys.readouterr().out

    @pytest.mark.parametrize("login", [None, "someone-else"], ids=["a-viewer", "another-login"])
    def test_anyone_else_on_an_owner_board_is_refused_everything(self, owner, kitting, login):
        key = kitting.build_here()
        assert owner.client().get(f"/api/kit/file/{key}/resume").status_code == 200   # the control
        c = owner.client(login=login)
        sentence = ("Only this board's owner can do that, and this sign-in isn't theirs. If "
                    "it should be, ask whoever runs this server.")
        for path in ("/api/kit/build", "/api/kit/answer"):
            r = c.post(path, json=KIT_ROW)
            assert r.status_code == 403 and r.json()["detail"] == sentence, path
        for url in (_kit_query(), f"/api/kit/file/{key}/resume", f"/api/kit/file/{key}/cover",
                    f"/api/kit/file/{key}/base-resume", "/api/tasks/anything"):
            r = c.get(url)
            assert r.status_code == 403, url
            assert r.json()["detail"] == sentence, url
            assert "Pat Doe" not in r.text and "PDF" not in r.text

    def test_a_lan_viewer_is_refused_everything(self, lan, kitting):
        key = kitting.build_here()
        c = lan.peer(LAN_PEER)
        for path in ("/api/kit/build", "/api/kit/answer"):
            assert c.post(path, json=KIT_ROW).status_code == 403, path
        for url in (_kit_query(), f"/api/kit/file/{key}/resume", f"/api/kit/file/{key}/cover",
                    "/api/tasks/anything"):
            r = c.get(url)
            assert r.status_code == 403 and "loopback-only" in r.json()["detail"], url

    def test_the_kit_reads_are_the_owners_and_the_machines(self, client):
        from pipeline.app import server
        kit_reads = {"/api/kit/{num}", "/api/kit/file/{key}/{kind}", "/api/tasks/{task_id}"}
        assert kit_reads <= server._LOCAL_ONLY_READS and kit_reads <= server._OWNER_READS
        assert {("POST", "/api/kit/build"), ("POST", "/api/kit/answer")} <= server._OWNER_MUTABLE
        assert server._CONTROL_ROUTES["kit-btn"] == ("POST", "/api/kit/build")


class TestKitAnswer:
    """`POST /api/kit/answer` keeps the person's answer to one question of a kit."""

    @staticmethod
    def _ask(kitting):
        """A built kit whose form asks two questions."""
        from pipeline import kit_files
        kitting.run()
        path = kit_files.kit_dir(kitting.co, KIT_URL, "Eng") / kit_files.QUESTIONS_JSON
        saved = json.loads(path.read_text(encoding="utf-8"))
        blank = {"hint": "", "options": [], "required": True, "by": "", "answer": "", "basis": "", "note": ""}
        saved["questions"] = [{**blank, "id": "q1", "label": "Tell us about a project", "kind": "long"},
                              {**blank, "id": "q2", "label": "Pronouns", "kind": "text", "by": "yours"}]
        path.write_text(json.dumps(saved), encoding="utf-8")

        def post(**body):
            return kitting.client.post("/api/kit/answer", json={
                **KIT_ROW, "id": "q1", "question": "Tell us about a project", "answer": "I built one.", **body})
        return post

    def test_a_saved_answer_reads_back_approved(self, kitting):
        r = self._ask(kitting)()
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        for questions in (r.json(), kitting.client.get(_kit_query()).json()["questions"]):
            assert [(i["status"], i["answer"]) for i in questions["items"]] == [
                ("approved", "I built one."), ("yours", "")]

    def test_what_is_refused(self, kitting):
        post = self._ask(kitting)
        for body, status in [({"id": "q2", "question": "Pronouns"}, 400), ({"id": "q9"}, 400),
                             ({"question": "Do you agree?"}, 400), ({"company": "Initech"}, 409)]:
            r = post(**body)
            assert r.status_code == status and r.json()["detail"], body
        assert kitting.client.get(_kit_query()).json()["questions"]["items"][0]["status"] == "blank"


class TestKitFileRoute:
    """A kit's file is named by its kit key and kind; the server derives the
    path and the name it is saved under, and sends it as a download nobody
    caches."""

    @staticmethod
    def _key():
        from pipeline import kit_files
        return kit_files.kit_key(KIT_URL, "Eng")

    def test_each_kind_with_its_type_as_an_attachment(self, kitting):
        kitting.run()
        c, key = kitting.client, self._key()
        for kind, media, name in [
            ("resume", "application/pdf", "Pat Doe - Resume.pdf"),
            ("cover", "text/plain; charset=utf-8", "Pat Doe - Cover letter (Acme).txt"),
            ("base-resume", "application/pdf", "Pat Doe - Resume.pdf"),
        ]:
            r = c.get(f"/api/kit/file/{key}/{kind}")
            assert r.status_code == 200, kind
            assert r.headers["content-type"] == media, kind
            assert r.headers["content-disposition"].startswith("attachment"), kind
            from urllib.parse import quote
            assert (f"filename*=utf-8''{quote(name)}" in r.headers["content-disposition"]
                    or f'filename="{name}"' in r.headers["content-disposition"]), kind
            assert r.headers["cache-control"] == "no-store", kind
            assert r.headers["x-content-type-options"] == "nosniff", kind
        assert c.get(f"/api/kit/file/{key}/cover").text.startswith("Dear Acme")

    @pytest.mark.parametrize("key", ["0123456789abcdef", "0123456789ABCDEF", "abc",
                                     "0123456789abcdef0", "%2e%2e"])
    def test_a_key_that_is_no_kit_is_a_404(self, kitting, key):
        kitting.run()
        assert kitting.client.get(f"/api/kit/file/{key}/resume").status_code == 404

    @pytest.mark.parametrize("kind", ["jd", "kit.json", "resume.pdf", "cover.md.role", "%2e%2e",
                                      "foo"])
    def test_a_kind_outside_the_three_is_refused(self, kitting, kind):
        """A 404 with a sentence, as a bad key gets — it used to be pydantic's
        422 validation list."""
        kitting.run()
        r = kitting.client.get(f"/api/kit/file/{self._key()}/{kind}")
        assert r.status_code == 404 and r.json()["detail"] == kitting.server._KIT_NO_SUCH_FILE

    def test_a_traversal_never_reaches_a_file(self, kitting):
        """A `..` segment is resolved before routing (it is then another
        route, or none) and an encoded slash is a segment of its own: no
        spelling is a file outside the kit."""
        kitting.run()
        for url in (f"/api/kit/file/{self._key()}/..%2F..%2Fcv.md",
                    "/api/kit/file/..%2F..%2F..%2Fcv.md/resume",
                    f"/api/kit/file/{self._key()}/../../../cv.md",
                    "/api/kit/file/../../cv.md"):
            r = kitting.client.get(url)
            assert r.status_code != 200 and "Pat Doe" not in r.text, url

    def test_an_owners_own_resume_outside_the_checkout_is_not_served(self, owner, kitting,
                                                                     tmp_path, monkeypatch):
        key = kitting.build_here()
        url = f"/api/kit/file/{key}/base-resume"
        assert owner.client().get(url).status_code == 200            # the one in the checkout
        elsewhere = tmp_path / "elsewhere.pdf"
        elsewhere.write_bytes(b"%PDF elsewhere")
        monkeypatch.setenv("RESUME_PATH", str(elsewhere))
        assert owner.client().get(url).status_code == 404
        monkeypatch.setenv(owner.module.UI_LAN_ENV, "")              # the machine itself may
        assert TestClient(owner.module.app, base_url="http://localhost").get(url).status_code == 200

    def test_a_missing_file_says_to_build_again(self, kitting):
        kitting.run()
        from pipeline import kit_files
        (kitting.co / kit_files.KITS_DIR / self._key() / "cover.md").unlink()
        r = kitting.client.get(f"/api/kit/file/{self._key()}/cover")
        assert r.status_code == 404 and r.json()["detail"] == kitting.server._KIT_FILE_GONE


class TestAddJobKeepsItsDescription:
    def test_the_description_it_evaluated_is_kept_in_the_kit(self, adding):
        from pipeline import kit_files
        assert adding.run()["status"] == "done"
        assert "Analyse claims data" in kit_files.read_jd(adding.co, "https://jobs.example.com/7", "Dev")

    def test_a_pasted_description_is_kept(self, adding):
        from pipeline import kit_files
        pasted = "We are hiring an analyst. " * 20
        assert adding.run(jd_text=pasted)["status"] == "done"
        assert kit_files.read_jd(adding.co, "https://jobs.example.com/7", "Dev") == pasted.strip()

    def test_it_is_kept_under_the_role_the_addition_carries(self, adding):
        """The link is a careers page, so the kit is the opening's: the role
        merge-tracker gives the new row (the addition's), not the summary's
        spelling of it — kept under that one, the row's kit never found it."""
        from pipeline import kit_files
        adding.answer = ADD_JOB_ANSWER.replace('"role": "Dev"', '"role": "Developer II"')
        assert adding.run()["status"] == "done"
        assert "Analyse claims data" in kit_files.read_jd(adding.co, "https://jobs.example.com/7",
                                                          "Dev")
        assert kit_files.read_jd(adding.co, "https://jobs.example.com/7", "Developer II") == ""

    def test_another_pages_text_is_not_kept(self, adding):
        """A 404 or a listing page is evaluated locally with a note, but its
        text is not the posting's and must not tailor a résumé later."""
        from pipeline import kit_files
        adding.fetch = ("expired", "http 404", "<html><body>" + "Page not found. " * 40 +
                        "</body></html>")
        assert adding.run()["status"] == "done"
        assert kit_files.read_jd(adding.co, "https://jobs.example.com/7", "Dev") == ""


class TestSkillOutput:
    """/api/skills/output serves a CLI skill's file: a file in career-ops/output
    by an exact name, typed by its suffix, as an attachment, and only to the
    person at the machine — it is their résumé."""

    @pytest.fixture
    def output(self, client):
        from pipeline.app import server
        out = server._career_ops_local() / "output"
        (out / "kits" / "0123456789abcdef").mkdir(parents=True)
        (out / ".lo-profile").mkdir()
        (out / "Acme - resume.pdf").write_bytes(b"%PDF")
        (out / "Acme - resume.md").write_text("# Pat", encoding="utf-8")
        (out / "Acme - resume.pdf.role").write_text("Eng", encoding="utf-8")
        (out / ".fit-abc.pdf").write_bytes(b"%PDF")
        (out / "notes.html").write_text("<script>", encoding="utf-8")
        return out

    @pytest.mark.parametrize("name, media", [
        ("Acme - resume.pdf", "application/pdf"),
        ("Acme - resume.md", "text/markdown; charset=utf-8"),
    ])
    def test_a_file_by_its_type_as_an_attachment(self, client, output, name, media):
        r = client.get(f"/api/skills/output/{name}")
        assert r.status_code == 200
        assert r.headers["content-type"] == media
        assert r.headers["content-disposition"].startswith("attachment")
        assert r.headers["cache-control"] == "no-store"

    @pytest.mark.parametrize("name", ["kits", ".lo-profile", "Acme - resume.pdf.role",
                                      ".fit-abc.pdf", "notes.html", "missing.pdf",
                                      "..%2fcv.md", "kits%2F0123456789abcdef"])
    def test_anything_else_is_a_404(self, client, output, name):
        assert client.get(f"/api/skills/output/{name}").status_code == 404

    def test_it_is_the_machines_only(self, owner, output):
        from pipeline.app import server
        assert "/api/skills/output/{filename}" in server._LOCAL_ONLY_READS
        assert "/api/skills/output/{filename}" not in server._OWNER_READS
        for login in (OWNER_LOGIN, None):
            r = owner.client(login=login).get("/api/skills/output/Acme - resume.pdf")
            assert r.status_code == 403


class TestRolePromptFromTheKit:
    def test_the_prompt_names_this_rows_kit_files_not_a_siblings(self, kitting):
        """It used to name `<Company> - resume.pdf`, tailored for whichever
        role at the company was built last."""
        from pipeline import kit_files
        kitting.run()
        key = kit_files.kit_key(KIT_URL, "Eng")
        mine = kitting.client.get("/api/handoff/role-prompt/1").json()["prompt"]
        # The prompt names real paths on this machine, so in its separator.
        assert str(Path(key, "resume.pdf")) in mine and str(Path(key, "cover.md")) in mine
        sibling = kitting.client.get("/api/handoff/role-prompt/2").json()["prompt"]
        assert key not in sibling and "no tailored copy cached" in sibling

    def test_the_identity_is_checked_when_the_page_sends_it(self, kitting):
        r = kitting.client.get("/api/handoff/role-prompt/1?company=Initech&role=Eng")
        assert r.status_code == 409
        assert kitting.client.get(
            "/api/handoff/role-prompt/1?company=Acme&role=Eng").status_code == 200


# ── Interview prep ──────────────────────────────────────────────────────────

PREP_ROW = KIT_ROW
PREP_REPORT_TEXT = ("# Evaluacion: Acme - Eng\n\n**Legitimacy:** High Confidence\n\n"
                    "## A) Resumen del Rol\nBuilds APIs.\n\n## F) Plan de Entrevistas\nSTAR: billing.\n")
PREP_ANSWER = ("## Process Overview\n- **Role:** Builds APIs <script>alert(1)</script>.\n\n"
               "## Likely Questions\n- Why Acme? [inferred from JD]\n")


def _prep_query(row=None, tail=""):
    from urllib.parse import urlencode
    row = dict(PREP_ROW if row is None else row)
    return f"/api/skills/prep/{row.pop('num')}{tail}?{urlencode(row)}"


@pytest.fixture
def prepping(kitting, monkeypatch):
    """The kit's copy (its tracker, CV, profile, PROFILE.md and key), with the
    reports its rows link written, and the provider's client stood in: the real
    caller builder runs, so the spend line counts what was sent. `h.answer` is
    what the model answers (or raises), `h.sent` each user message, `h.gate`
    holds a call until opened; `h.start` posts a prep and `h.run` waits for it
    as the page does."""
    from types import SimpleNamespace
    from pipeline import batch_evaluate
    co = kitting.co
    for name in ("001-acme.md", "002-acme.md"):
        (co / "reports" / name).write_text(PREP_REPORT_TEXT, encoding="utf-8")
    h = SimpleNamespace(server=kitting.server, co=co, client=kitting.client, kitting=kitting,
                        answer=PREP_ANSWER, sent=[], gate=None)

    def single(provider, model, **_):
        def call(system, user):
            h.sent.append(user)
            if h.gate is not None:
                assert h.gate.wait(10), "the test never opened the gate"
            if isinstance(h.answer, BaseException):
                raise h.answer
            return h.answer
        return call
    monkeypatch.setattr(batch_evaluate, "_build_single_caller", single)

    def start(c=None, **body):
        return (c or kitting.client).post("/api/skills/start",
                                          json={"skill": "interview-prep", **PREP_ROW, **body})

    def run(c=None, **body):
        r = start(c, **body)
        assert r.status_code == 200, r.text
        return kitting.wait(c, r.json()["task_id"])

    def prep_here():
        """Row 1's prep on disk without a request (LAN mode refuses an
        unsigned local client)."""
        from pipeline.app import skills
        skills.interview_prep_markdown(co, company="Acme", role="Eng", report_num="001",
                                       report_file=co / "reports" / "001-acme.md",
                                       caller=lambda system, user: PREP_ANSWER)

    h.start, h.run, h.wait, h.prep_here = start, run, kitting.wait, prep_here
    h.path = co / "interview-prep" / "acme-eng.md"
    return h


class TestInterviewPrep:
    """One role's interview prep, written on the server: a POST that starts it
    and answers its task id, the shared task poll, and the prep's two reads by
    row. Everything the person reads is the owner's and the machine's only."""

    def test_a_prep_runs_and_reads_back(self, prepping, capsys):
        from pipeline.app import skills
        task = prepping.run(notes="Zoom with Dana, 30 minutes")
        assert task["status"] == "done" and task["kind"] == "prep"
        assert task["steps"] == [skills.PREP_STEP_READ, skills.PREP_STEP_WRITE,
                                 skills.PREP_STEP_SAVE]
        assert task["result"] == {"report_num": "001"}
        assert "Zoom with Dana, 30 minutes" in prepping.sent[0]
        r = prepping.client.get(_prep_query())
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        view = r.json()
        assert view["exists"] and view["ours"] and not view["stale"]
        assert view["from_report"] == view["current_report"] == "001"
        assert view["prepared_at"] == __import__("datetime").date.today().isoformat()
        assert view["building"] is None
        assert "Process Overview" in view["html"] and "Prepared without live web research" in view["html"]
        lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("[spend]")]
        assert lines == [f"[spend] mode=local feature=prep provider=gemini "
                         f"model={prepping.server.PROVIDER_DEFAULTS['gemini']} calls=1"]

    def test_model_markup_is_rendered_as_text(self, prepping):
        prepping.run()
        html = prepping.client.get(_prep_query()).json()["html"]
        assert "<script>" not in html and "&lt;script&gt;" in html

    def test_the_poll_says_nothing_personal(self, prepping):
        task = prepping.run(notes="Pat Doe meets Dana")
        assert set(task) == {"kind", "status", "steps", "elapsed", "result"}
        assert "Pat Doe" not in json.dumps(task) and "Dana" not in json.dumps(task)

    def test_no_prep_yet(self, prepping):
        view = prepping.client.get(_prep_query()).json()
        assert view["exists"] is False and view["html"] == "" and view["building"] is None
        r = prepping.client.get(_prep_query(tail="/file"))
        assert r.status_code == 404 and r.json()["detail"] == prepping.server._PREP_NONE

    def test_the_file_downloads_as_markdown(self, prepping):
        prepping.run()
        r = prepping.client.get(_prep_query(tail="/file"))
        assert r.status_code == 200
        assert r.headers["content-type"] == "text/markdown; charset=utf-8"
        assert r.headers["cache-control"] == "no-store"
        assert 'attachment; filename="acme-eng.md"' in r.headers["content-disposition"]
        assert r.text == prepping.path.read_text(encoding="utf-8")

    def test_a_tab_open_across_a_refresh_is_told_to_reload(self, prepping):
        r = prepping.start(company="Initech")
        assert r.status_code == 409 and "has been reloaded" in r.json()["detail"]
        for tail in ("", "/file"):
            r = prepping.client.get(_prep_query({**PREP_ROW, "role": "Director"}, tail))
            assert r.status_code == 409 and "open the interview prep again" in r.json()["detail"]
        assert prepping.sent == []

    def test_an_unknown_skill_is_a_404(self, prepping):
        r = prepping.client.post("/api/skills/start", json={"skill": "apply", **PREP_ROW})
        assert r.status_code == 404 and prepping.sent == []

    def test_notes_over_the_cap_are_refused(self, prepping):
        from pipeline.app import skills
        r = prepping.start(notes="n" * (skills.PREP_NOTES_MAX + 1))
        assert r.status_code == 400 and r.json()["detail"] == prepping.server._PREP_NOTES_TOO_LONG
        assert prepping.run(notes="n" * skills.PREP_NOTES_MAX)["status"] == "done"

    def test_a_role_without_its_report_here(self, prepping, monkeypatch):
        row = {"num": "3", "company": "Globex", "role": "Dev", "url": ""}
        r = prepping.client.post("/api/skills/start", json={"skill": "interview-prep", **row})
        assert r.status_code == 409 and r.json()["detail"] == prepping.server._PREP_NO_REPORT
        monkeypatch.setattr(state_sync, "cloud_links_report", lambda num: num == "003")
        r = prepping.client.post("/api/skills/start", json={"skill": "interview-prep", **row})
        assert r.status_code == 409 and r.json()["detail"] == state_sync.REPORT_NOT_HERE_YET
        assert prepping.sent == []

    def test_readiness_is_features_answer(self, prepping, monkeypatch):
        from pipeline.app import features
        monkeypatch.delenv("GEMINI_API_KEY")
        r = prepping.start()
        assert r.status_code == 503
        assert r.json()["detail"] == features.first_blocker(
            features.interview_prep_gaps(prepping.co, hosted=False)).message
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        (prepping.co / "cv.md").unlink()
        (prepping.co / "config" / "profile.yml").unlink()
        assert prepping.start().status_code == 409
        assert prepping.sent == []

    def test_a_prep_there_is_replaced_only_when_asked(self, prepping):
        from pipeline.app import skills
        prepping.run()
        r = prepping.start()
        assert r.status_code == 409 and r.json()["detail"] == skills.PREP_EXISTS
        prepping.answer = "## Process Overview\nthe second one\n"
        assert prepping.run(force=True)["status"] == "done"
        assert "the second one" in prepping.path.read_text(encoding="utf-8")

    @staticmethod
    def _agents(prepping):
        prepping.path.parent.mkdir(parents=True)
        prepping.path.write_text("# Interview Intel: Acme — Eng\n\n**Sources:** 14 Glassdoor "
                                 "reviews\n\n## Process Overview\nresearched\n", encoding="utf-8")

    def test_an_agents_prep_is_shown_and_never_replaced(self, prepping):
        self._agents(prepping)
        for force in (False, True):
            r = prepping.start(force=force)
            assert r.status_code == 409 and "isn't replaced" in r.json()["detail"]
            assert "career-ops/interview-prep/acme-eng.md" in r.json()["detail"]
        view = prepping.client.get(_prep_query()).json()
        assert view["exists"] and not view["ours"] and "researched" in view["html"]
        assert view["from_report"] == "" and view["stale"] is False
        assert prepping.sent == []

    def test_an_owner_is_told_who_can_move_it(self, prepping, owner):
        self._agents(prepping)
        r = prepping.start(owner.client(), force=True)
        assert r.status_code == 409 and "career-ops" not in r.json()["detail"]
        assert r.json()["detail"].endswith("Ask whoever runs this server.")

    def test_a_prep_from_an_earlier_evaluation_is_stale(self, prepping):
        prepping.run()
        apps = prepping.co / "data" / "applications.md"
        apps.write_text(apps.read_text(encoding="utf-8").replace(
            "[001](reports/001-acme.md)", "[004](reports/004-acme.md)"), encoding="utf-8")
        view = prepping.client.get(_prep_query()).json()
        assert view["stale"] is True and view["from_report"] == "001"
        assert view["current_report"] == "004" and view["other_opening"] is False

    @staticmethod
    def _two_openings(prepping):
        """Row 4: a second opening at Acme titled Eng (another req), so its prep
        has row 1's file name."""
        apps = prepping.co / "data" / "applications.md"
        apps.write_text(KIT_TRACKER + (
            "| 4 | 2026-12-02 | Acme | Eng | 3.9/5 | Evaluated | ❌ | [005](reports/005-acme.md) "
            "| https://www.linkedin.com/jobs/view/105 — req 8812 |\n"), encoding="utf-8")
        (prepping.co / "reports" / "005-acme.md").write_text(PREP_REPORT_TEXT, encoding="utf-8")
        return {"num": "4", "company": "Acme", "role": "Eng",
                "url": "https://www.linkedin.com/jobs/view/105"}

    def test_another_openings_prep_is_said_to_be_its(self, prepping):
        """Two openings with one title share a file (career-ops' naming). The
        other one's prep is not this role "evaluated again since", and its
        Prepare is not "Prepare again"."""
        row4 = self._two_openings(prepping)
        assert prepping.run()["status"] == "done"
        view = prepping.client.get(_prep_query(row4)).json()
        assert view["exists"] and view["ours"] and view["other_opening"] is True
        assert view["stale"] is False
        assert view["from_report"] == "001" and view["current_report"] == "005"
        r = prepping.start(**row4)
        assert r.status_code == 409
        assert r.json()["detail"] == prepping.server._PREP_OTHER_OPENING.format(num="001")
        assert prepping.run(**row4, force=True)["status"] == "done"
        assert prepping.client.get(_prep_query()).json()["other_opening"] is True
        assert prepping.client.get(_prep_query(row4)).json()["other_opening"] is False

    def test_a_second_opening_is_not_handed_the_first_ones_task(self, prepping):
        """Asked while the other opening's prep is being written, a request is
        refused by the work slot — not answered with that prep's task, which
        dropped its notes and showed the other posting's prep as its own."""
        row4 = self._two_openings(prepping)
        prepping.gate = threading.Event()
        first = prepping.start(notes="Interview A")
        try:
            r = prepping.start(**row4, notes="Interview B on Teams")
            assert r.status_code == 409
            assert r.json()["detail"] == prepping.server._WORK_BUSY["prep"]
            assert prepping.client.get(_prep_query(row4)).json()["building"] is None
            assert prepping.client.get(_prep_query()).json()["building"] == first.json()["task_id"]
        finally:
            prepping.gate.set()
        assert prepping.wait(None, first.json()["task_id"])["status"] == "done"
        assert all("Interview B" not in sent for sent in prepping.sent)

    def test_a_re_evaluation_keeps_a_non_latin_roles_prep(self, prepping):
        """A title career-ops has no slug for is named by its posting, so the
        prep is still found, and said to be from the earlier evaluation, once
        the role has a new report number."""
        apps = prepping.co / "data" / "applications.md"
        row = ("| 5 | 2026-12-02 | Sony | ソフトウェアエンジニア | 4.1/5 | Evaluated | ❌ | "
               "[006](reports/006-sony.md) | https://www.linkedin.com/jobs/view/106 — ok |\n")
        apps.write_text(KIT_TRACKER + row, encoding="utf-8")
        for num in ("006", "007"):
            (prepping.co / "reports" / f"{num}-sony.md").write_text(PREP_REPORT_TEXT,
                                                                    encoding="utf-8")
        target = {"num": "5", "company": "Sony", "role": "ソフトウェアエンジニア",
                  "url": "https://www.linkedin.com/jobs/view/106"}
        assert prepping.run(**target)["status"] == "done"
        assert [p.name for p in (prepping.co / "interview-prep").iterdir()][0].startswith(
            "posting-")
        apps.write_text(KIT_TRACKER + row.replace("[006](reports/006-sony.md)",
                                                  "[007](reports/007-sony.md)"),
                        encoding="utf-8")
        view = prepping.client.get(_prep_query(target)).json()
        assert view["exists"] and view["stale"] is True and view["from_report"] == "006"
        assert view["current_report"] == "007"

    def test_a_fully_non_latin_row_is_marked_kitted_and_prepared(self, prepping):
        """A row whose company and role have no Latin letter or digit keyed as
        the empty identity, which row_locator refused, so the board answered
        "the board changed" to its status write, its kit and its prep."""
        apps = prepping.co / "data" / "applications.md"
        url = "https://www.linkedin.com/jobs/view/105"
        apps.write_text(KIT_TRACKER + (
            "| 5 | 2026-12-02 | 株式会社テスト | データアナリスト | 4.1/5 | Evaluated | ❌ | "
            f"[005](reports/005-test.md) | {url} — ok |\n"
            "| 6 | 2026-12-02 | Яндекс | Аналитик | 4.0/5 | Evaluated | ❌ | "
            "[006](reports/006-ya.md) | https://www.linkedin.com/jobs/view/106 — ok |\n"),
            encoding="utf-8")
        (prepping.co / "reports" / "005-test.md").write_text(PREP_REPORT_TEXT, encoding="utf-8")
        target = {"num": "5", "company": "株式会社テスト", "role": "データアナリスト", "url": url}
        r = prepping.client.post("/api/status", json={**target, "status": "Applied"})
        assert r.status_code == 200, r.text
        shown = {row["num"]: row["status"] for row in prepping.client.get("/api/jobs").json()["rows"]}
        assert shown["5"] == "Applied" and shown["6"] == "Evaluated"
        assert prepping.run(**target)["status"] == "done"
        view = prepping.client.get(_prep_query(target)).json()
        assert view["exists"] and view["ours"] and view["from_report"] == "005"
        r = prepping.kitting.start(**target)
        assert r.status_code == 200 and r.json()["task_id"], r.text
        prepping.kitting.wait(None, r.json()["task_id"])
        # Another fully non-Latin row is another identity, not the same empty
        # one: a write naming it lands on it (row_locator places by identity),
        # never on row 5.
        r = prepping.client.post("/api/status", json={**target, "company": "Яндекс",
                                                      "role": "Аналитик", "status": "SKIP"})
        assert r.status_code == 200, r.text
        shown = {row["num"]: row["status"] for row in prepping.client.get("/api/jobs").json()["rows"]}
        assert shown["5"] == "Applied" and shown["6"] == "SKIP"

    def test_answers_nested_two_or_three_spaces_render_under_their_question(self, prepping):
        """Models nest the CommonMark way; Python-Markdown nests only at four
        spaces, and rendered as written every answer read as another
        question. The view widens the nesting; the file keeps the model's."""
        prepping.answer = (
            "## Likely Questions\n\n"
            '1. "Walk me through your current role." [inferred from JD]\n'
            "   - Lead with the no-show model.\n"
            "2. Why Acme? [inferred from JD]\n"
            "  - Tie it to the billing migration.\n")
        prepping.run()
        html = prepping.client.get(_prep_query()).json()["html"]
        ol = html[html.index("<ol>"):html.index("</ol>") + 5]
        assert ol.count("<li>") == 4 and ol.count("<ul>") == 2
        assert re.search(r"<li>\"Walk me through your current role\.\" \[inferred from JD\]"
                         r"<ul>\s*<li>Lead with the no-show model\.</li>\s*</ul>\s*</li>", ol)
        assert re.search(r"<li>Why Acme\? \[inferred from JD\]<ul>\s*"
                         r"<li>Tie it to the billing migration\.</li>", ol)
        text = prepping.path.read_text(encoding="utf-8")
        assert "\n   - Lead with the no-show model." in text
        assert "\n  - Tie it to the billing migration." in text

    def test_the_same_role_preparing_is_that_task(self, prepping):
        prepping.gate = threading.Event()
        first = prepping.start()
        try:
            second = prepping.start(force=True)
            assert second.status_code == 200
            assert second.json()["task_id"] == first.json()["task_id"]
            assert prepping.client.get(_prep_query()).json()["building"] == first.json()["task_id"]
            other = prepping.start(**{"num": "2", "role": "Data Eng",
                                      "url": "https://www.linkedin.com/jobs/view/102"})
            assert other.status_code == 409
            assert other.json()["detail"] == prepping.server._WORK_BUSY["prep"]
        finally:
            prepping.gate.set()
        assert prepping.wait(None, first.json()["task_id"])["status"] == "done"
        assert prepping.server._work_running is None

    def test_a_kit_and_a_prep_refuse_each_other(self, prepping):
        server, kitting = prepping.server, prepping.kitting
        prepping.gate = threading.Event()
        started = prepping.start()
        try:
            r = kitting.start()
            assert r.status_code == 409 and r.json()["detail"] == server._WORK_BUSY["prep"]
        finally:
            prepping.gate.set()
        prepping.wait(None, started.json()["task_id"])
        kitting.gate = kitting.Event()
        built = kitting.start()
        try:
            r = prepping.start(force=True)
            assert r.status_code == 409 and r.json()["detail"] == server._WORK_BUSY["kit"]
        finally:
            kitting.gate.set()
        kitting.wait(None, built.json()["task_id"])

    @pytest.mark.parametrize("holder", ["add_job", "setup"])
    def test_an_add_job_or_a_save_holds_it_off(self, prepping, monkeypatch, holder):
        server = prepping.server
        monkeypatch.setattr(server, "_work_running", (holder, "running"))
        r = prepping.start()
        assert r.status_code == 409 and r.json()["detail"] == server._WORK_BUSY[holder]
        assert prepping.sent == []

    def test_a_prep_holds_off_an_add_job_and_a_save(self, adding, saving, monkeypatch):
        """The kit above holds the slot for real; an Add-Job and a Save ask the
        same slot (_refuse_while_working), held here by a prep."""
        server = adding.server
        monkeypatch.setattr(server, "_work_running", ("prep", "writing"))
        r = adding.start()
        assert r.status_code == 409 and r.json()["detail"] == server._WORK_BUSY["prep"]
        assert adding.calls == []
        r = saving.post()
        assert r.status_code == 409 and r.json()["detail"] == server._WORK_BUSY["prep"]
        assert saving.nothing_written()

    def test_a_failed_call_says_so_and_frees_the_slot(self, prepping):
        prepping.answer = RuntimeError("401 invalid api key for gemini")
        task = prepping.run()
        assert task["status"] == "error" and "invalid api key" in task["error"]
        assert prepping.server._work_running is None and not prepping.path.exists()

    def test_a_crash_is_said_locally_and_frees_the_slot(self, prepping, monkeypatch):
        def boom(*a, **k):
            raise KeyError("unexpected")
        monkeypatch.setattr(prepping.server.skills, "interview_prep_markdown", boom)
        task = prepping.run()
        assert task["status"] == "error" and "KeyError" in task["error"]
        assert prepping.server._work_running is None

    def test_the_owner_prepares_and_reads_theirs(self, prepping, owner, capsys):
        c = owner.client()
        assert prepping.run(c)["status"] == "done"
        assert c.get(_prep_query()).json()["ours"] is True
        assert c.get(_prep_query(tail="/file")).status_code == 200
        assert "[spend] mode=owner feature=prep" in capsys.readouterr().out

    def test_an_owners_failure_is_a_sentence(self, prepping, owner, capsys):
        prepping.answer = RuntimeError("401 invalid api key: /var/lib/millhand/secret path")
        task = prepping.run(owner.client())
        assert task["error"] == prepping.server._OWNER_PREP_FAILED
        assert "secret path" in capsys.readouterr().out

    def test_an_owners_crash_is_a_sentence(self, prepping, owner, monkeypatch, capsys):
        def boom(*a, **k):
            raise KeyError("/var/lib/millhand/secret")
        monkeypatch.setattr(prepping.server.skills, "interview_prep_markdown", boom)
        task = prepping.run(owner.client())
        assert task["error"] == prepping.server._OWNER_PREP_CRASHED
        assert "secret" in capsys.readouterr().out

    @pytest.mark.parametrize("login", [None, "someone-else"], ids=["a-viewer", "another-login"])
    def test_anyone_else_on_an_owner_board_is_refused_everything(self, prepping, owner, login):
        prepping.prep_here()
        assert owner.client().get(_prep_query()).status_code == 200  # the control
        c = owner.client(login=login)
        sentence = ("Only this board's owner can do that, and this sign-in isn't theirs. If "
                    "it should be, ask whoever runs this server.")
        r = prepping.start(c)
        assert r.status_code == 403 and r.json()["detail"] == sentence
        for url in (_prep_query(), _prep_query(tail="/file"), "/api/tasks/anything"):
            r = c.get(url)
            assert r.status_code == 403 and r.json()["detail"] == sentence, url
            assert "Process Overview" not in r.text

    def test_a_lan_viewer_is_refused_everything(self, prepping, lan):
        prepping.prep_here()
        c = lan.peer(LAN_PEER)
        assert prepping.start(c).status_code == 403
        for url in (_prep_query(), _prep_query(tail="/file"), "/api/tasks/anything"):
            r = c.get(url)
            assert r.status_code == 403 and "loopback-only" in r.json()["detail"], url

    def test_the_launchpads_prep_stays_the_machines(self, prepping, owner, monkeypatch):
        """The board's prep is the owner's; the launchpad's — a CLI agent's
        command, or a terminal opened on this server — is not, whatever the
        skill: the gate refuses both routes before any of their code runs."""
        server = prepping.server
        ran = []
        monkeypatch.setattr(server.skills, "skill_command", lambda *a, **k: ran.append("cmd"))
        monkeypatch.setattr(server.skills, "launch_in_terminal",
                            lambda *a, **k: ran.append("launch"))
        monkeypatch.setattr(server, "scrub_profile_yml_files", lambda co: ran.append("scrub"))
        c = owner.client()
        for path, body in (("/api/skills/run", {"skill": "interview-prep", "num": "1",
                                                 "path": "cli"}),
                           ("/api/skills/run", {"skill": "interview-prep", "num": "1",
                                                 "path": "api"}),
                           ("/api/skills/launch", {"skill": "interview-prep", "num": "1"})):
            r = c.post(path, json=body)
            assert r.status_code == 403, path
            assert r.json()["detail"] == "That isn't available on the hosted board."
        assert ran == []
        assert ("POST", "/api/skills/run") not in server._OWNER_MUTABLE
        assert ("POST", "/api/skills/launch") not in server._OWNER_MUTABLE
        assert _past_the_gate(c, "/api/skills/start").status_code != 403

    def test_the_prep_reads_are_the_owners_and_the_machines(self, client):
        from pipeline.app import server
        reads = {"/api/skills/prep/{num}", "/api/skills/prep/{num}/file", "/api/tasks/{task_id}"}
        assert reads <= server._LOCAL_ONLY_READS and reads <= server._OWNER_READS
        assert ("POST", "/api/skills/start") in server._OWNER_MUTABLE
        assert server._CONTROL_ROUTES["prep-btn"] == ("POST", "/api/skills/start")
        assert server.skills.SKILLS["interview-prep"]["api"] is False


class TestAnotherNameForThisMachine:
    """A web page whose name is pointed at 127.0.0.1 (DNS rebinding) is its own origin to
    the browser, so only the Host header tells it from the board's own page."""

    @pytest.mark.parametrize("host,ok", [
        ("localhost:8000", True), ("127.0.0.1:8000", True), ("[::1]:8000", True), ("evil.example:8000", False),
        ("localhost.evil.example", False), ("", False)])
    def test_it_reads_none_of_what_is_the_persons(self, client, host, ok):
        for url in ("/api/kit/1", "/api/application/1", "/api/onboard/load-config"):
            r = client.get(url, headers={"Host": host})
            assert (r.status_code == 403 and "localhost" in r.json()["detail"]) is not ok, url

    def test_the_board_itself_still_opens(self, client):
        assert client.get("/api/jobs", headers={"Host": "board.home.example"}).status_code == 200
