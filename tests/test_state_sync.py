"""Tests for pipeline/state_sync.py — the Push and Refresh cores, FastAPI-free.

The route tests in test_app_server.py drive these through HTTP, and they skip
wholesale where fastapi is not installed; these run everywhere, which is the
point of the module."""

import ast
import json
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from pipeline import state_sync
from pipeline._batch_common import read_process_lock
from pipeline.app import data
from tests.conftest import nameless

ROOT = Path(__file__).resolve().parent.parent

TRACKER = (
    "# Applications Tracker\n"
    "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
    "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
    "| 1 | 2026-05-27 | Acme | Eng | 4.2/5 | Evaluated | ❌ | [001](reports/001-acme.md) | APPLY |\n"
)


@pytest.fixture
def career_ops(tmp_path):
    co = tmp_path / "career-ops"
    (co / "data").mkdir(parents=True)
    (co / "data" / "applications.md").write_text(TRACKER, encoding="utf-8")
    return co


@pytest.fixture
def offline(monkeypatch):
    """No successful run, so Push uses the local base; returns the dispatches."""
    monkeypatch.setattr(state_sync.gh, "latest_successful_run", lambda *a, **k: None)
    sent = []
    monkeypatch.setattr(state_sync.gh, "trigger_workflow", lambda *a: sent.append(a))
    return sent


def daily_only(run):
    """gh.latest_successful_run finding `run` for the daily and nothing for
    Export Reports: a copy that has never exported, which is most of them. The
    tests below link reports they never write, so a Refresh's backfill asks."""
    return lambda workflows, *a, **k: run if workflows == state_sync.PIPELINE_WORKFLOWS else None


@pytest.fixture
def pulled():
    """A cloud tracker an earlier pull left (state_sync.CLOUD_TRACKER_FILE), the
    same rows as the local one — what an offline Push resolves against."""
    state_sync.CLOUD_TRACKER_FILE.parent.mkdir(parents=True, exist_ok=True)
    state_sync.CLOUD_TRACKER_FILE.write_text(TRACKER, encoding="utf-8")


# ── Import shape ─────────────────────────────────────────────────────────────

def test_importable_without_ui_deps():
    """A non-UI caller runs where the UI's dependencies are not installed — the
    daily's venv is requirements.txt only. A fresh interpreter, because conftest
    has already imported the server into this one, so blocking the names here
    would prove nothing."""
    probe = ("import sys; sys.modules['fastapi'] = None; sys.modules['pydantic'] = None; "
             "sys.modules['markdown'] = None; "
             "import pipeline.state_sync as m; "
             "assert m.push_pending and m.refresh and m.SyncError")
    res = subprocess.run([sys.executable, "-c", probe], cwd=ROOT,
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


# ── Path isolation ───────────────────────────────────────────────────────────

class TestPathIsolation:
    """UI_CACHE is rmtree'd before every download. The isolation that keeps a
    test off the real one used to be three per-fixture assignments on the
    server module; it is one conftest autouse fixture now, and these hold it."""

    def test_both_paths_point_into_this_tests_tmp(self, tmp_path):
        for path in (state_sync.UI_CACHE, state_sync.PUSHED_OVERRIDES_FILE,
                     state_sync.CLOUD_TRACKER_FILE, state_sync.SYNC_LOCK_FILE,
                     state_sync.SAVED_OVERRIDES_FILE, state_sync.REPORT_EXPORT_CACHE,
                     state_sync.REPORT_EXPORT_FILE):
            assert path.is_relative_to(tmp_path)

    def test_every_ui_cache_path_the_module_holds_is_isolated(self, tmp_path):
        """The list above is a list someone has to extend. The next path this
        module adds under .ui-cache — the export's scratch dir is wiped like
        UI_CACHE — fails here until conftest redirects it."""
        held = {name: value for name, value in vars(state_sync).items()
                if isinstance(value, Path) and name.isupper() and name != "ROOT"}
        assert {"UI_CACHE", "REPORT_EXPORT_CACHE", "REPORT_EXPORT_FILE"} <= set(held)
        assert [name for name, path in held.items() if not path.is_relative_to(tmp_path)] == []

    def test_the_server_binds_no_copy_of_them(self):
        """A copy bound in server.py is one a test could redirect while the
        core went on using — and wiping — the real path."""
        tree = ast.parse((ROOT / "pipeline" / "app" / "server.py").read_text(encoding="utf-8"))
        bound = set()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                bound |= {t.id for t in node.targets if isinstance(t, ast.Name)}
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                bound.add(node.target.id)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                bound |= {a.asname or a.name for a in node.names}
        assert "state_sync" in bound, "the scan stopped seeing the server's imports"
        assert not bound & {"UI_CACHE", "PUSHED_OVERRIDES_FILE", "CLOUD_TRACKER_FILE",
                            "SYNC_LOCK_FILE", "SAVED_OVERRIDES_FILE", "REPORT_EXPORT_CACHE",
                            "REPORT_EXPORT_FILE"}


# ── Push ─────────────────────────────────────────────────────────────────────

class TestPushPending:
    def test_nothing_pending_is_a_400(self, career_ops, offline):
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.push_pending(career_ops)
        assert e.value.status == 400
        assert offline == []

    def test_no_tracker_is_a_409(self, tmp_path, offline):
        data.record_status_override("1", "Applied")
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.push_pending(tmp_path / "no-career-ops")
        assert e.value.status == 409

    def test_dispatches_and_moves_the_edit_to_the_pushed_overlay(self, career_ops, offline, pulled):
        data.record_status_override("1", "Applied")
        assert state_sync.push_pending(career_ops) == {
            "pushed": 1, "saved_locally": 0, "unresolved": 0, "save_failed": 0, "base": "local"}
        ((workflow, fields),) = offline
        assert workflow == state_sync.EDIT_WORKFLOW
        assert nameless(json.loads(fields["status_overrides_json"])) == {"1": "Applied"}
        assert data.load_status_overrides() == {}
        assert state_sync.load_pushed_overrides() == {"1": "Applied"}

    def test_an_edit_made_during_the_dispatch_stays_pending(self, career_ops, monkeypatch, pulled):
        # The card is dragged again while gh is dispatching: the cloud receives
        # the old status, so the new one must survive the clear for the next push.
        monkeypatch.setattr(state_sync.gh, "latest_successful_run", lambda *a, **k: None)
        monkeypatch.setattr(state_sync.gh, "trigger_workflow",
                            lambda *a: data.record_status_override("1", "Rejected"))
        data.record_status_override("1", "Applied")
        state_sync.push_pending(career_ops)
        assert data.load_status_overrides() == {"1": "Rejected"}

    def test_a_scratch_dir_it_cannot_empty_is_an_error_not_offline(self, career_ops, monkeypatch):
        # gh.download_artifact ignores rmtree errors; a surviving file would make
        # `gh run download` fail as a GhError, which Push reads as offline and
        # so skips its clobber guard without saying so.
        monkeypatch.setattr(state_sync.gh, "latest_successful_run",
                            lambda *a, **k: {"databaseId": 1})
        state_sync.UI_CACHE.mkdir(parents=True)

        def held(path):
            raise PermissionError(32, "in use")
        monkeypatch.setattr(state_sync.shutil, "rmtree", held)
        data.record_status_override("1", "Applied")
        with pytest.raises(PermissionError):
            state_sync.push_pending(career_ops)
        assert data.load_status_overrides() == {"1": "Applied"}

    def test_a_failed_dispatch_is_a_502_and_the_edit_stays_pending(self, career_ops, monkeypatch,
                                                                  pulled):
        monkeypatch.setattr(state_sync.gh, "latest_successful_run", lambda *a, **k: None)

        def fail(*a):
            raise state_sync.gh.GhError("edit-tracker.yml not found")
        monkeypatch.setattr(state_sync.gh, "trigger_workflow", fail)
        data.record_status_override("1", "Applied")
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.push_pending(career_ops)
        assert e.value.status == 502 and "edit-tracker" in e.value.detail
        assert data.load_status_overrides() == {"1": "Applied"}

    def test_both_override_files_are_written_under_their_process_lock(self, career_ops, offline,
                                                                      pulled, monkeypatch):
        """The overrides are edited from more than one process (the UI, a local
        run's subprocess, a Push outside the UI), and the thread lock alone
        serializes only threads."""
        data.record_status_override("1", "Applied")
        holders = []

        save = data.save_status_overrides

        def watching(overrides, path=None):
            path = path or data.STATUS_OVERRIDES_FILE
            holders.append((path.name, read_process_lock(data.override_lock_path(path))[0]))
            save(overrides, path)
        monkeypatch.setattr(data, "save_status_overrides", watching)
        state_sync.push_pending(career_ops)
        assert holders == [(data.STATUS_OVERRIDES_FILE.name, os.getpid()),        # the clear
                           (state_sync.PUSHED_OVERRIDES_FILE.name, os.getpid())]  # the overlay
        for path in (data.STATUS_OVERRIDES_FILE, state_sync.PUSHED_OVERRIDES_FILE):
            assert not data.override_lock_path(path).exists()   # released


# ── The pushed overlay ───────────────────────────────────────────────────────

class TestPushedOverlay:
    @staticmethod
    def _row(num, status):
        return {"num": num, "status": status, "status_canonical": status}

    def test_shows_a_pushed_status_until_an_artifact_catches_up(self):
        data.save_status_overrides({"1": "Applied", "2": "Rejected"}, state_sync.PUSHED_OVERRIDES_FILE)
        rows = [self._row("1", "Evaluated"), self._row("2", "Rejected")]
        state_sync.apply_pushed_overlay(rows)
        assert rows[0]["status_canonical"] == "Applied"
        assert state_sync.load_pushed_overrides() == {"1": "Applied"}   # 2 caught up

    def test_keeps_an_entry_a_push_rewrote_since_the_load(self, monkeypatch):
        """The self-clean re-reads under the lock: a Push that lands between the
        load and the clean has written a NEW status for that row, not yet in
        any artifact, and dropping it would revert the card."""
        data.save_status_overrides({"2": "Rejected"}, state_sync.PUSHED_OVERRIDES_FILE)
        load = data.load_status_overrides
        first = []

        def push_lands_after_the_first_load(path=None):
            got = load(path)
            if not first:
                first.append(got)
                data.save_status_overrides({"2": "Interview"}, path)
            return got
        monkeypatch.setattr(data, "load_status_overrides", push_lands_after_the_first_load)
        state_sync.apply_pushed_overlay([self._row("2", "Rejected")])
        assert load(state_sync.PUSHED_OVERRIDES_FILE) == {"2": "Interview"}


# ── Refresh ──────────────────────────────────────────────────────────────────

class TestRefresh:
    def test_no_successful_run_is_a_404(self, career_ops, offline):
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.refresh(career_ops)
        assert e.value.status == 404

    def test_offline_is_a_502_and_leaves_local_intact(self, career_ops, monkeypatch):
        def fail(*a, **k):
            raise state_sync.gh.GhError("billing limit reached")
        monkeypatch.setattr(state_sync.gh, "latest_successful_run", fail)
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.refresh(career_ops)
        assert e.value.status == 502 and "last-synced" in e.value.detail
        assert (career_ops / "data" / "applications.md").read_text(encoding="utf-8") == TRACKER

    def test_merges_the_artifact(self, career_ops, tmp_path, monkeypatch):
        art = tmp_path / "dl" / "pipeline-output-7"
        (art / "data").mkdir(parents=True)
        (art / "data" / "applications.md").write_text(
            TRACKER.replace("| 1 | 2026-05-27 | Acme |", "| 9 | 2026-05-27 | Refreshed Co |"),
            encoding="utf-8")
        monkeypatch.setattr(state_sync.gh, "latest_successful_run",
                            daily_only({"databaseId": 7, "createdAt": "t", "displayTitle": "Daily"}))
        monkeypatch.setattr(state_sync.gh, "download_artifact", lambda run_id, dest: art)
        result = state_sync.refresh(career_ops)
        assert (result["run_id"], result["created_at"], result["title"]) == (7, "t", "Daily")
        assert "Refreshed Co" in (career_ops / "data" / "applications.md").read_text(encoding="utf-8")


# ── Rows the cloud tracker does not have (M2) ────────────────────────────────

HEADER = (
    "# Applications Tracker\n"
    "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
    "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
)


def _tracker(*rows):
    """rows: (num, company, role, status[, notes])."""
    lines = []
    for num, company, role, status, *notes in rows:
        lines.append(f"| {num} | 2026-12-01 | {company} | {role} | 4.2/5 | {status} | ❌ "
                     f"| [{num:03d}](reports/{num:03d}-x.md) | {notes[0] if notes else 'APPLY'} |\n")
    return HEADER + "".join(lines)


ACME = (1, "Acme", "Eng", "Evaluated")
# Two reqs for one title at one employer — several sites of one hospital, the
# case merge-tracker keeps apart by their req ids and posting URLs.
MERCY = ("Mercy Health", "Patient Access Rep")
R100, R200 = "https://jobs.example/mercy/r-100", "https://jobs.example/mercy/r-200"


class TestPulledDescriptions:
    def test_a_refresh_keeps_them_in_their_kits(self, career_ops, tmp_path, monkeypatch):
        art = tmp_path / "artifact"
        (art / "data").mkdir(parents=True)
        (art / "data" / "applications.md").write_text(
            (career_ops / "data" / "applications.md").read_text(encoding="utf-8"),
            encoding="utf-8")
        (art / "jds").mkdir()
        (art / "jds" / "0123456789abcdef.txt").write_text("THE JD", encoding="utf-8")
        monkeypatch.setattr(state_sync.gh, "latest_successful_run",
                            daily_only({"databaseId": 7}))
        monkeypatch.setattr(state_sync.gh, "download_artifact", lambda run_id, dest: art)
        state_sync.refresh(career_ops)
        kept = career_ops / "output" / "kits" / "0123456789abcdef" / "jd.txt"
        assert kept.read_text(encoding="utf-8") == "THE JD\n"


class TestLocalOnlyRows:
    """A role only this board has — an Add-Job, a local run — has a number
    every Refresh may change (reconcile_trackers renumbers it after the cloud's
    max) and no row in the cloud for Push to send its status to: edit-tracker
    applies a payload by number alone, so a local number marks someone else's
    role there (#254)."""

    @pytest.fixture
    def board(self, tmp_path, monkeypatch):
        """Local: Acme (shared with the cloud, #1) and Beta (Add-Job, #2). The
        cloud as last pulled: Acme alone. `cloud(...)` sets what the next pull
        downloads; `sent` collects the dispatches."""
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(
            _tracker(ACME, (2, "Beta", "Analyst", "Evaluated")), encoding="utf-8")
        state_sync.CLOUD_TRACKER_FILE.parent.mkdir(parents=True, exist_ok=True)
        state_sync.CLOUD_TRACKER_FILE.write_text(_tracker(ACME), encoding="utf-8")
        sent = []
        monkeypatch.setattr(state_sync.gh, "trigger_workflow", lambda *a: sent.append(a))
        monkeypatch.setattr(state_sync.gh, "latest_successful_run", lambda *a, **k: None)

        class Board:
            career_ops = co
            dispatches = sent

            @staticmethod
            def cloud(*rows):
                art = tmp_path / f"dl-{len(rows)}-{id(rows)}" / "pipeline-output-1"
                (art / "data").mkdir(parents=True)
                (art / "data" / "applications.md").write_text(_tracker(*rows), encoding="utf-8")
                monkeypatch.setattr(state_sync.gh, "latest_successful_run",
                                    daily_only({"databaseId": 1}))
                monkeypatch.setattr(state_sync.gh, "download_artifact", lambda run_id, dest: art)

            @staticmethod
            def rows():
                return data.parse_applications(co / "data" / "applications.md", commutable=())

            @classmethod
            def shown(cls):
                """{company: (num, status)} as the board shows them."""
                rows = cls.rows()
                state_sync.apply_pushed_overlay(rows)
                data.apply_pending_overlay(rows, data.load_status_overrides())
                return {r["company"]: (r["num"], r["status_canonical"]) for r in rows}

            @classmethod
            def by_url(cls):
                """{posting URL: (num, status)} as the board shows them, for
                rows a company name cannot tell apart."""
                rows = cls.rows()
                state_sync.apply_pushed_overlay(rows)
                data.apply_pending_overlay(rows, data.load_status_overrides())
                return {r["posting_url"]: (r["num"], r["status_canonical"])
                        for r in rows if r["posting_url"]}

            @classmethod
            def drag(cls, company, status):
                rows = cls.rows()
                row = next(r for r in rows if r["company"] == company)
                data.record_row_status(rows, row, status)

            @classmethod
            def drag_num(cls, num, status):
                rows = cls.rows()
                data.record_row_status(rows, next(r for r in rows if r["num"] == num), status)

            @staticmethod
            def twins():
                """Both Mercy reqs, only on this board, at #2 and #3."""
                (co / "data" / "applications.md").write_text(_tracker(
                    ACME, (2, *MERCY, "Evaluated", f"req R-100 — {R100}"),
                    (3, *MERCY, "Evaluated", f"req R-200 — {R200}")), encoding="utf-8")

        return Board

    def test_two_reqs_sharing_a_title_keep_their_own_status_through_a_renumber(self, board):
        """The cloud gains one row — the gap between the two — so R-200's old
        number now names R-100, which has the same company and role. The
        Applied stays on the req it was set on, on the board and in the file
        Push writes; on the key alone it moved to R-100."""
        board.twins()
        board.drag_num("3", "Applied")                                 # R-200
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        state_sync.refresh(board.career_ops)
        assert board.by_url() == {R100: ("3", "Evaluated"), R200: ("4", "Applied")}
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        assert board.dispatches == [] and data.load_status_overrides() == {}
        assert board.by_url() == {R100: ("3", "Evaluated"), R200: ("4", "Applied")}

    def test_and_when_the_shift_is_not_the_gap(self, board):
        """The old number then names a cloud row and the title two rows: on the
        title alone the change was placed on neither, unseen and never sent."""
        board.twins()
        board.drag_num("3", "Applied")
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"), (3, "Delta", "Ops", "Evaluated"),
                    (4, "Eps", "QA", "Evaluated"))
        state_sync.refresh(board.career_ops)
        assert board.by_url() == {R100: ("5", "Evaluated"), R200: ("6", "Applied")}
        result = state_sync.push_pending(board.career_ops)
        assert (result["saved_locally"], result["unresolved"]) == (1, 0)
        assert board.by_url() == {R100: ("5", "Evaluated"), R200: ("6", "Applied")}

    def test_a_drag_follows_its_row_through_a_renumber(self, board):
        board.drag("Beta", "Applied")
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))       # takes Beta's number
        state_sync.refresh(board.career_ops)
        assert board.shown() == {"Acme": ("1", "Evaluated"), "Gamma": ("2", "Evaluated"),
                                 "Beta": ("3", "Applied")}

    def test_push_saves_it_locally_and_dispatches_nothing_for_it(self, board):
        board.drag("Beta", "Applied")
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        state_sync.refresh(board.career_ops)
        result = state_sync.push_pending(board.career_ops)
        assert result == {"pushed": 0, "saved_locally": 1, "unresolved": 0, "save_failed": 0,
                          "base": "refreshed"}
        assert board.dispatches == []
        assert data.load_status_overrides() == {}
        assert state_sync.load_pushed_overrides() == {}            # never a cloud number
        assert board.shown()["Beta"] == ("3", "Applied")           # in the file now
        # The next Refresh keeps a local-only row's cells, status included.
        state_sync.refresh(board.career_ops)
        assert board.shown()["Beta"] == ("3", "Applied")

    def test_push_reads_the_overrides_after_its_own_pull(self, board):
        """The daily's artifact lands and the person pushes before the hourly
        Refresh, so the Push's own pull is the one that renumbers. It anchors a
        bare entry (a drag from before drags carried identity) to Beta before
        renumbering; a snapshot taken before the pull still held the bare #2,
        which then named the cloud's new #2 and was dispatched there."""
        data.save_status_overrides({"2": "Applied"})
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        assert board.dispatches == []
        assert board.shown() == {"Acme": ("1", "Evaluated"), "Gamma": ("2", "Evaluated"),
                                 "Beta": ("3", "Applied")}

    def test_a_cloud_row_drag_still_dispatches_beside_it(self, board):
        board.drag("Acme", "Interview")
        board.drag("Beta", "Applied")
        result = state_sync.push_pending(board.career_ops)      # offline: the last pulled cloud tracker
        assert (result["pushed"], result["saved_locally"], result["base"]) == (1, 1, "local")
        ((_, fields),) = board.dispatches
        assert nameless(json.loads(fields["status_overrides_json"])) == {"1": "Interview"}
        assert state_sync.load_pushed_overrides() == {"1": "Interview"}

    def test_an_identity_override_on_a_local_only_row_is_saved_not_dispatched(self, board):
        """Handoff outcomes, re-check Discards and merge reopens queue
        identity-anchored overrides; one on a local-only row used to dispatch
        its local number — and kept as unresolved, it would nag "Push 1 change"
        after every Push."""
        apps = board.career_ops / "data" / "applications.md"
        data.record_status_changes(apps, [("2", "Applied", "Beta", "Analyst")])
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        assert board.dispatches == []
        assert data.load_status_overrides() == {}
        assert board.shown()["Beta"] == ("3", "Applied")

    def test_a_pending_drag_reaches_the_row_when_the_cloud_picks_the_role_up(self, board):
        """The daily scraped the same job: Beta is now a cloud row, #3, and the
        cloud's new #2 sits where Beta was. The drag still names Beta."""
        board.drag("Beta", "Applied")
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"), (3, "Beta", "Analyst", "Evaluated"))
        state_sync.refresh(board.career_ops)
        assert board.shown()["Gamma"] == ("2", "Evaluated")
        assert board.shown()["Beta"] == ("3", "Applied")
        state_sync.push_pending(board.career_ops)
        ((_, fields),) = board.dispatches
        assert nameless(json.loads(fields["status_overrides_json"])) == {"3": "Applied"}

    def test_a_status_set_here_is_kept_when_the_cloud_picks_the_role_up(self, board):
        """The cloud wins a shared row verbatim, so the Applied a Push saved on
        Beta went back to Evaluated — and the person might apply twice."""
        board.drag("Beta", "Applied")
        state_sync.push_pending(board.career_ops)                  # saved locally
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"), (3, "Beta", "Analyst", "Evaluated"))
        assert state_sync.refresh(board.career_ops)["kept_statuses"] == 1
        assert board.shown()["Beta"] == ("3", "Applied")
        assert data.override_identity(data.load_status_overrides()["3"]) == ("Beta", "Analyst")
        state_sync.push_pending(board.career_ops)
        ((_, fields),) = board.dispatches
        assert nameless(json.loads(fields["status_overrides_json"])) == {"3": "Applied"}

    def test_a_newer_pending_change_is_not_overwritten_by_the_carry(self, board):
        """Applied was saved here, then the person moved Beta on to Interview;
        when the cloud picks Beta up, the carry of the file's Applied must not
        land beside the pending Interview, or the older status is what Push
        sends."""
        board.drag("Beta", "Applied")
        state_sync.push_pending(board.career_ops)                  # saved locally
        board.drag("Beta", "Interview")
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"), (3, "Beta", "Analyst", "Evaluated"))
        assert state_sync.refresh(board.career_ops)["kept_statuses"] == 0
        assert board.shown()["Beta"] == ("3", "Interview")
        state_sync.push_pending(board.career_ops)
        ((_, fields),) = board.dispatches
        assert nameless(json.loads(fields["status_overrides_json"])) == {"3": "Interview"}

    def test_a_second_drag_after_a_renumber_replaces_the_first(self, board):
        """Beta's first change is still under #2, which the Refresh gave to
        Gamma. The second drag on Beta must replace it, and a drag on Gamma must
        not push it somewhere it is walked after the newer one."""
        board.drag("Beta", "Applied")
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        state_sync.refresh(board.career_ops)
        board.drag("Beta", "Interview")
        board.drag("Gamma", "Rejected")
        assert board.shown() == {"Acme": ("1", "Evaluated"), "Gamma": ("2", "Rejected"),
                                 "Beta": ("3", "Interview")}

    def test_a_handoff_outcome_under_a_renumbered_slot_keeps_the_pending_drag(self, board):
        board.drag("Beta", "Applied")
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        state_sync.refresh(board.career_ops)
        data.record_status_changes(board.career_ops / "data" / "applications.md",
                                   [("2", "Discarded", "Gamma", "New")])
        assert board.shown() == {"Acme": ("1", "Evaluated"), "Gamma": ("2", "Discarded"),
                                 "Beta": ("3", "Applied")}

    def test_a_status_the_cloud_moved_since_the_last_pull_is_not_carried_back(self, board):
        """Another board on the same copy (or a hand-run Edit Tracker) moved
        Acme back to Evaluated. The Applied here was the cloud's, mirrored at
        the last pull — not set on this board — and offering it to Push as
        "roles the cloud just picked up" would undo that writer's change."""
        applied = _tracker((1, "Acme", "Eng", "Applied"))
        (board.career_ops / "data" / "applications.md").write_text(applied, encoding="utf-8")
        state_sync.CLOUD_TRACKER_FILE.write_text(applied, encoding="utf-8")
        board.cloud(ACME)
        assert state_sync.refresh(board.career_ops)["kept_statuses"] == 0
        assert data.load_status_overrides() == {}
        assert board.shown()["Acme"] == ("1", "Evaluated")

    def test_a_carry_onto_a_number_an_old_push_holds_is_still_queued(self, board):
        """An old Push sent Beta's local #2, and the cloud's #2 is now Gamma, a
        role this board saved Applied on. Both come back as pending: the push
        meant for Beta, and Gamma's Applied, which that entry must not mask."""
        (board.career_ops / "data" / "applications.md").write_text(_tracker(
            ACME, (2, "Beta", "Analyst", "Evaluated"), (3, "Gamma", "New", "Applied")),
            encoding="utf-8")
        data.save_status_overrides({"2": "Applied"}, state_sync.PUSHED_OVERRIDES_FILE)
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        state_sync.refresh(board.career_ops)
        assert board.shown() == {"Acme": ("1", "Evaluated"), "Gamma": ("2", "Applied"),
                                 "Beta": ("3", "Applied")}

    def test_a_pushed_revert_is_not_carried_back(self, board):
        """The person moved a cloud row back to Evaluated and pushed; the next
        artifact shows Evaluated while the local file still holds the Applied
        the last artifact had. That is their revert, not a status to keep."""
        apps = board.career_ops / "data" / "applications.md"
        apps.write_text(_tracker((1, "Acme", "Eng", "Applied")), encoding="utf-8")
        data.save_status_overrides({"1": "Evaluated"}, state_sync.PUSHED_OVERRIDES_FILE)
        board.cloud(ACME)
        assert state_sync.refresh(board.career_ops)["kept_statuses"] == 0
        assert data.load_status_overrides() == {}

    def test_a_legacy_bare_entry_is_anchored_before_the_renumber(self, board):
        data.save_status_overrides({"2": "Applied"})               # a drag from before
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        state_sync.refresh(board.career_ops)
        assert data.load_status_overrides()["2"] == {
            "status": "Applied", "company": "Beta", "role": "Analyst"}
        assert board.shown()["Gamma"] == ("2", "Evaluated")
        assert board.shown()["Beta"] == ("3", "Applied")

    def test_a_pushed_entry_off_its_row_goes_back_to_pending(self, board, capsys):
        """A Push from before this fix sent Beta's local number; the overlay
        would paint Applied on the cloud's #2 for good. Reported as a change
        put back, not as a status kept for a role the cloud just picked up."""
        data.save_status_overrides({"2": "Applied"}, state_sync.PUSHED_OVERRIDES_FILE)
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        result = state_sync.refresh(board.career_ops)
        assert (result["requeued"], result["kept_statuses"]) == (1, 0)
        assert "number the cloud has given another role" in capsys.readouterr().out
        assert state_sync.load_pushed_overrides() == {}
        assert board.shown()["Gamma"] == ("2", "Evaluated")
        assert board.shown()["Beta"] == ("3", "Applied")
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        assert board.dispatches == []

    def test_a_pushed_entry_on_its_own_row_stays(self, board):
        data.save_status_overrides({"1": "Applied"}, state_sync.PUSHED_OVERRIDES_FILE)
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        state_sync.refresh(board.career_ops)
        assert state_sync.load_pushed_overrides() == {"1": "Applied"}
        assert data.load_status_overrides() == {}

    def test_a_bare_key_naming_no_row_is_dropped_at_push(self, board, capsys):
        data.save_status_overrides({"9": "Applied"})
        result = state_sync.push_pending(board.career_ops)
        assert (result["pushed"], result["saved_locally"], result["unresolved"]) == (0, 0, 0)
        assert data.load_status_overrides() == {}
        assert "no row has that number" in capsys.readouterr().out

    def test_offline_with_no_pulled_cloud_tracker_keeps_everything(self, board):
        """Nothing can be told to be a cloud row, and guessing "local" would
        save a cloud row's change here, where the next Refresh reverts it."""
        state_sync.CLOUD_TRACKER_FILE.unlink()
        board.drag("Acme", "Interview")
        board.drag("Beta", "Applied")
        before = data.load_status_overrides()
        apps_before = (board.career_ops / "data" / "applications.md").read_text(encoding="utf-8")
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.push_pending(board.career_ops)
        assert e.value.status == 409 and "2 changes are kept" in e.value.detail
        assert board.dispatches == []
        assert data.load_status_overrides() == before
        assert (board.career_ops / "data" / "applications.md").read_text(encoding="utf-8") == apps_before

    def test_a_failed_download_leaves_the_last_pulled_cloud_tracker(self, board, monkeypatch):
        """UI_CACHE is wiped before every download; the snapshot lives beside
        it, as the override files do, and the wipe must not reach them."""
        (state_sync.UI_CACHE / "pipeline-output-0").mkdir(parents=True)   # an earlier download
        monkeypatch.setattr(state_sync.gh, "latest_successful_run",
                            lambda *a, **k: {"databaseId": 1})

        def fail(*a, **k):
            raise state_sync.gh.GhError("artifact expired")
        monkeypatch.setattr(state_sync.gh, "download_artifact", fail)
        board.drag("Beta", "Applied")
        board.drag("Acme", "Interview")
        result = state_sync.push_pending(board.career_ops)
        assert (result["saved_locally"], result["pushed"], result["base"]) == (1, 1, "local")
        assert not state_sync.UI_CACHE.exists()                        # it did wipe
        assert state_sync.CLOUD_TRACKER_FILE.exists()
        assert state_sync.load_pushed_overrides() == {"1": "Interview"}
        assert data.load_status_overrides(state_sync.SAVED_OVERRIDES_FILE) != {}

    def test_a_dispatch_failure_still_saves_the_local_change_and_says_so(self, board, monkeypatch):
        def fail(*a):
            raise state_sync.gh.GhError("edit-tracker.yml not found")
        monkeypatch.setattr(state_sync.gh, "trigger_workflow", fail)
        board.drag("Acme", "Interview")
        board.drag("Beta", "Applied")
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.push_pending(board.career_ops)
        assert e.value.status == 502 and "1 change to roles the cloud doesn't have" in e.value.detail
        assert board.shown()["Beta"] == ("2", "Applied")
        assert [data.override_status(v) for v in data.load_status_overrides().values()] == ["Interview"]

    def test_a_merge_that_fails_leaves_the_last_cloud_tracker(self, board, monkeypatch):
        """The cloud tracker Push resolves against moves with the local one.
        Written ahead of a merge that then failed, an offline Push dispatched
        cloud numbers the local rows did not hold yet, the pushed overlay
        painted them on the wrong role, and the next pull queued that status
        on a role nobody touched."""
        before = state_sync.CLOUD_TRACKER_FILE.read_text(encoding="utf-8")
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))

        def fail(*a):
            raise PermissionError(13, "a report is open in another program")
        monkeypatch.setattr(state_sync.data, "sync_pulled_tracker", fail)
        with pytest.raises(PermissionError):
            state_sync.refresh(board.career_ops)
        assert state_sync.CLOUD_TRACKER_FILE.read_text(encoding="utf-8") == before

    def test_an_artifact_without_a_tracker_keeps_the_last_cloud_tracker(self, board, tmp_path,
                                                                       monkeypatch):
        """The merge skips it, so it must not blank the snapshot either: every
        Push after it would refuse with "no copy of the cloud tracker"."""
        before = state_sync.CLOUD_TRACKER_FILE.read_text(encoding="utf-8")
        art = tmp_path / "dl-reports-only" / "pipeline-output-1"
        (art / "reports").mkdir(parents=True)
        monkeypatch.setattr(state_sync.gh, "latest_successful_run", daily_only({"databaseId": 1}))
        monkeypatch.setattr(state_sync.gh, "download_artifact", lambda run_id, dest: art)
        state_sync.refresh(board.career_ops)
        assert state_sync.CLOUD_TRACKER_FILE.read_text(encoding="utf-8") == before

    @staticmethod
    def _snapshot_fails(monkeypatch):
        write = state_sync.atomic_write_text

        def full_disk(path, text):
            if Path(path) == state_sync.CLOUD_TRACKER_FILE:
                raise OSError(28, "No space left on device")
            write(path, text)
        monkeypatch.setattr(state_sync, "atomic_write_text", full_disk)
        return write

    def test_a_cloud_tracker_that_cannot_be_saved_is_not_left_behind(self, board, monkeypatch):
        """The merge has written, so the Refresh succeeds — and says what it
        could not do. The older copy left behind read Gamma as this board's own,
        so a Push saved a SKIP set on it here, where the next Refresh's
        cloud-wins put Evaluated back (a SKIP is the pipeline's, never carried)."""
        self._snapshot_fails(monkeypatch)
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        result = state_sync.refresh(board.career_ops)
        assert "Couldn't save a copy of the cloud tracker" in result["warning"]
        assert not state_sync.CLOUD_TRACKER_FILE.exists()
        assert board.shown()["Gamma"] == ("2", "Evaluated")
        # Offline, there is now nothing to tell cloud rows by: refused, all kept.
        board.drag("Gamma", "SKIP")
        monkeypatch.setattr(state_sync.gh, "latest_successful_run", lambda *a, **k: None)
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.push_pending(board.career_ops)
        assert e.value.status == 409 and board.dispatches == []
        assert [data.override_status(v) for v in data.load_status_overrides().values()] == ["SKIP"]

    def test_a_push_plans_against_the_tracker_its_own_pull_merged(self, board, monkeypatch):
        """Even when that pull could not save its copy either: re-read from
        disk, the plan saw the older copy and saved Gamma's SKIP here."""
        self._snapshot_fails(monkeypatch)
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        state_sync.refresh(board.career_ops)
        board.drag("Gamma", "SKIP")
        result = state_sync.push_pending(board.career_ops)
        assert (result["pushed"], result["saved_locally"]) == (1, 0)
        assert "Couldn't save a copy of the cloud tracker" in result["warning"]
        ((_, fields),) = board.dispatches
        assert nameless(json.loads(fields["status_overrides_json"])) == {"2": "SKIP"}

    def test_a_carried_status_that_cannot_be_saved_leaves_the_tracker_unmerged(self, board,
                                                                                monkeypatch):
        """This pull is the only one that sees the local Applied beside the
        cloud's Evaluated; once the merge writes, it is gone."""
        apps = board.career_ops / "data" / "applications.md"
        apps.write_text(_tracker(ACME, (2, "Beta", "Analyst", "Applied")), encoding="utf-8")
        before = apps.read_text(encoding="utf-8")
        write = data.atomic_write_text

        def full_disk(path, text):
            if Path(path) == data.STATUS_OVERRIDES_FILE:
                raise OSError(28, "No space left on device")
            write(path, text)
        monkeypatch.setattr(data, "atomic_write_text", full_disk)
        board.cloud(ACME, (2, "Beta", "Analyst", "Evaluated"))
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.refresh(board.career_ops)
        assert e.value.status == 500
        assert apps.read_text(encoding="utf-8") == before


    # ── review round 2 ──────────────────────────────────────────────────────

    def test_a_cloud_twins_change_survives_a_re_evaluation_onto_another_posting(self, board):
        """Two cloud reqs share a title and say nothing else apart; the daily
        re-evaluates #3 onto a re-post, so its newest posting is not the one
        the drag recorded. The old one is still in its Notes (merge-tracker
        keeps them first), and that is where the change stays — it used to
        vanish from the board and sit unpushable for good."""
        r300 = "https://jobs.example/mercy/r-300"
        twins = (ACME, (2, *MERCY, "Evaluated", R100), (3, *MERCY, "Evaluated", R200))
        apps = board.career_ops / "data" / "applications.md"
        apps.write_text(_tracker(*twins), encoding="utf-8")
        state_sync.CLOUD_TRACKER_FILE.write_text(_tracker(*twins), encoding="utf-8")
        board.drag_num("3", "Applied")
        board.cloud(ACME, (2, *MERCY, "Evaluated", R100),
                    (3, *MERCY, "Evaluated", f"{R200} — Re-eval 2026-12-04 (4.2→4.4): {r300}"))
        state_sync.refresh(board.career_ops)
        assert board.by_url() == {R100: ("2", "Evaluated"), r300: ("3", "Applied")}
        result = state_sync.push_pending(board.career_ops)
        assert (result["pushed"], result["unresolved"]) == (1, 0)
        ((_, fields),) = board.dispatches
        assert nameless(json.loads(fields["status_overrides_json"])) == {"3": "Applied"}

    def test_dragging_a_twin_again_replaces_a_change_nothing_can_place(self, board):
        """With no trace of its posting left (an older merge-tracker replaces
        Notes on an update), nothing says which twin the change was set on: it
        is not shown, and it is not guessed. Setting the card again is the
        person's word on it, and must replace it, not strand it as `3~1`."""
        r300 = "https://jobs.example/mercy/r-300"
        twins = (ACME, (2, *MERCY, "Evaluated", R100), (3, *MERCY, "Evaluated", R200))
        apps = board.career_ops / "data" / "applications.md"
        apps.write_text(_tracker(*twins), encoding="utf-8")
        state_sync.CLOUD_TRACKER_FILE.write_text(_tracker(*twins), encoding="utf-8")
        board.drag_num("3", "Applied")
        board.cloud(ACME, (2, *MERCY, "Evaluated", R100), (3, *MERCY, "Evaluated", r300))
        state_sync.refresh(board.career_ops)
        assert board.by_url() == {R100: ("2", "Evaluated"), r300: ("3", "Evaluated")}
        board.drag_num("3", "Applied")
        assert list(data.load_status_overrides()) == ["3"]
        result = state_sync.push_pending(board.career_ops)
        assert (result["pushed"], result["unresolved"]) == (1, 0)
        assert data.load_status_overrides() == {}

    def _cloud_has_r100(self, board):
        """The cloud as last pulled, and the board: Acme and Mercy R-100 (#2)."""
        both = (ACME, (2, *MERCY, "Evaluated", f"req R-100 — {R100}"))
        state_sync.CLOUD_TRACKER_FILE.write_text(_tracker(*both), encoding="utf-8")
        return both

    def test_a_second_req_only_this_board_has_never_reaches_the_clouds_first(self, board):
        """An Add-Job brought R-200 (#3) beside the cloud's R-100. Its change
        used to fall back onto R-100 by title at the next pull — and be sent
        to the cloud as an Applied on a req the person never touched. The req
        ids say it is another opening, so it is this board's alone: saved here,
        and kept, cells and all, beside the cloud's R-100 by every pull."""
        both = self._cloud_has_r100(board)
        (board.career_ops / "data" / "applications.md").write_text(_tracker(
            *both, (3, *MERCY, "Evaluated", f"req R-200 — {R200}")), encoding="utf-8")
        board.drag_num("3", "Applied")
        result = state_sync.push_pending(board.career_ops)              # offline
        assert (result["pushed"], result["saved_locally"], result["unresolved"]) == (0, 1, 0)
        board.cloud(*both)
        state_sync.refresh(board.career_ops)
        assert board.by_url() == {R100: ("2", "Evaluated"), R200: ("3", "Applied")}
        assert data.load_status_overrides() == {} and board.dispatches == []

    def test_and_not_in_one_push_whose_own_pull_drops_it(self, board):
        both = self._cloud_has_r100(board)
        (board.career_ops / "data" / "applications.md").write_text(_tracker(
            *both, (3, *MERCY, "Evaluated", f"req R-200 — {R200}")), encoding="utf-8")
        board.drag_num("3", "Applied")
        board.cloud(*both)
        assert state_sync.push_pending(board.career_ops)["pushed"] == 0
        assert board.dispatches == []
        assert board.by_url() == {R100: ("2", "Evaluated"), R200: ("3", "Applied")}

    def test_a_status_saved_on_one_req_is_not_carried_onto_another(self, board):
        """Applied was saved on R-200, a req only this board had; the daily then
        picked up R-100 — the same title, another req. Carried by title, the
        Applied landed on R-100 and Push sent it; refused but merged by title,
        R-200's row was dropped and the Applied with it, with nothing pending
        and no word said. R-200 is another opening, and its row stays."""
        (board.career_ops / "data" / "applications.md").write_text(_tracker(
            ACME, (2, *MERCY, "Evaluated", f"req R-200 — {R200}")), encoding="utf-8")
        board.drag_num("2", "Applied")
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        board.cloud(ACME, (2, *MERCY, "Evaluated", f"req R-100 — {R100}"))
        assert state_sync.refresh(board.career_ops)["kept_statuses"] == 0
        assert board.by_url() == {R100: ("2", "Evaluated"), R200: ("3", "Applied")}
        assert data.load_status_overrides() == {}

    def test_and_a_pending_one_stays_on_its_req_through_a_drag_on_the_other(self, board):
        """Not yet pushed: the change was placed on no row once its row was
        dropped, and the next drag on the cloud's req discarded it as
        stranded."""
        (board.career_ops / "data" / "applications.md").write_text(_tracker(
            ACME, (2, *MERCY, "Evaluated", f"req R-200 — {R200}")), encoding="utf-8")
        board.drag_num("2", "Applied")
        board.cloud(ACME, (2, *MERCY, "Evaluated", f"req R-100 — {R100}"))
        state_sync.refresh(board.career_ops)
        assert board.by_url() == {R100: ("2", "Evaluated"), R200: ("3", "Applied")}
        board.drag_num("2", "SKIP")                                     # R-100
        assert board.by_url() == {R100: ("2", "SKIP"), R200: ("3", "Applied")}
        result = state_sync.push_pending(board.career_ops)
        assert (result["pushed"], result["saved_locally"], result["unresolved"]) == (1, 1, 0)
        ((_, fields),) = board.dispatches
        assert nameless(json.loads(fields["status_overrides_json"])) == {"2": "SKIP"}

    def test_and_carried_when_the_cloud_picks_that_req_up_too(self, board):
        """Kept beside the cloud's other req, the row's status must still be
        carried the day the cloud gets this req as well — paired by req id,
        not refused for sharing a title — or that pull drops the row and the
        status with it."""
        (board.career_ops / "data" / "applications.md").write_text(_tracker(
            ACME, (2, *MERCY, "Evaluated", f"req R-200 — {R200}")), encoding="utf-8")
        board.drag_num("2", "Applied")
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        board.cloud(ACME, (2, *MERCY, "Evaluated", f"req R-100 — {R100}"))
        state_sync.refresh(board.career_ops)
        board.cloud(ACME, (2, *MERCY, "Evaluated", f"req R-100 — {R100}"),
                    (3, *MERCY, "Evaluated", f"req R-200 — {R200}"))
        assert state_sync.refresh(board.career_ops)["kept_statuses"] == 1
        assert board.by_url() == {R100: ("2", "Evaluated"), R200: ("3", "Applied")}
        state_sync.push_pending(board.career_ops)
        ((_, fields),) = board.dispatches
        assert nameless(json.loads(fields["status_overrides_json"])) == {"3": "Applied"}

    # One posting, evaluated by an Add-Job here and by the daily, whose Notes
    # merge-tracker's req pattern happens to read two ids out of ("posting
    # 30+ days old", "job 2 of 3"). The posting both name is one role, and
    # the Add-Job's link is the one the person pasted, as pasted, where the
    # daily's is the canonical one JobSpy builds.
    DAILY = "https://www.linkedin.com/jobs/view/4012345678"
    PASTED = [DAILY, f"{DAILY}/", f"{DAILY}/?trackingId=abc&refId=def"]

    @staticmethod
    def _here(url):
        return f"{url} — strong fit; posting 30+ days old"

    @staticmethod
    def _in_cloud(url):
        return f"{url} — good match, job 2 of 3 openings"

    @pytest.mark.parametrize("pasted", PASTED, ids=["canonical", "trailing-slash", "tracking"])
    def test_one_posting_read_as_two_reqs_is_one_role_at_the_pull(self, board, pasted):
        """Told apart by those ids, the merge kept the board's row as a second
        card for the posting, and the Applied saved on it was never carried
        onto the cloud's."""
        (board.career_ops / "data" / "applications.md").write_text(_tracker(
            ACME, (2, *MERCY, "Evaluated", self._here(pasted))), encoding="utf-8")
        board.drag_num("2", "Applied")
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        board.cloud(ACME, (2, *MERCY, "Evaluated", self._in_cloud(self.DAILY)))
        assert state_sync.refresh(board.career_ops)["kept_statuses"] == 1
        assert [r["req_id"] for r in board.rows()] == ["", "2"]          # the cloud's row alone
        assert board.by_url() == {self.DAILY: ("2", "Applied")}
        state_sync.push_pending(board.career_ops)
        ((_, fields),) = board.dispatches
        assert nameless(json.loads(fields["status_overrides_json"])) == {"2": "Applied"}

    @pytest.mark.parametrize("pasted", PASTED, ids=["canonical", "trailing-slash", "tracking"])
    def test_and_a_pending_change_on_it_reaches_the_clouds_row(self, board, pasted):
        """Not yet pushed: the change was placed on the board's row only, and
        Push saved it there rather than sending it."""
        (board.career_ops / "data" / "applications.md").write_text(_tracker(
            ACME, (2, *MERCY, "Evaluated", self._here(pasted))), encoding="utf-8")
        board.drag_num("2", "Applied")
        board.cloud(ACME, (2, *MERCY, "Evaluated", self._in_cloud(self.DAILY)))
        state_sync.refresh(board.career_ops)
        assert [r["req_id"] for r in board.rows()] == ["", "2"]
        assert board.by_url() == {self.DAILY: ("2", "Applied")}
        result = state_sync.push_pending(board.career_ops)
        assert (result["pushed"], result["saved_locally"], result["unresolved"]) == (1, 0, 0)
        ((_, fields),) = board.dispatches
        assert nameless(json.loads(fields["status_overrides_json"])) == {"2": "Applied"}

    def test_two_reqs_behind_one_careers_page_stay_two_at_the_pull(self, board):
        """A careers page names no one posting, so req ids that disagree behind
        it still make two openings: the cloud picking up one req keeps the
        other's row and the status saved on it."""
        page = "https://careers.mercyhealth.example/"
        (board.career_ops / "data" / "applications.md").write_text(_tracker(
            ACME, (2, *MERCY, "Evaluated", f"req R-200 — {page}")), encoding="utf-8")
        board.drag_num("2", "Applied")
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        board.cloud(ACME, (2, *MERCY, "Evaluated", f"req R-100 — {page}"))
        state_sync.refresh(board.career_ops)
        assert [(r["num"], r["req_id"], r["status_canonical"]) for r in board.rows()] == [
            ("1", "", "Evaluated"), ("2", "R-100", "Evaluated"), ("3", "R-200", "Applied")]
        assert data.load_status_overrides() == {} and board.dispatches == []

    def test_a_blank_company_row_takes_a_drag_and_a_legacy_entry(self, board):
        """A row whose Company cell is blank (a pre-#6062 headerless merge, a
        hand edit). Its identity is "" and a role, which no row matched — so a
        drag with its posting URL got 409 every time, and a legacy bare entry
        was stamped at the first pull into a change nothing could show or
        push."""
        url = "https://jobs.example/blank/1"
        (board.career_ops / "data" / "applications.md").write_text(_tracker(
            ACME, (2, "", "Analyst", "Evaluated", url)), encoding="utf-8")
        rows = board.rows()
        assert data.target_row(rows, "2", "", "Analyst", url)["num"] == "2"
        data.save_status_overrides({"2": "Applied"})                  # a drag from before
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        state_sync.refresh(board.career_ops)
        assert board.by_url()[url] == ("3", "Applied")
        result = state_sync.push_pending(board.career_ops)
        assert (result["saved_locally"], result["unresolved"]) == (1, 0)
        assert board.by_url()[url] == ("3", "Applied") and data.load_status_overrides() == {}

    def test_a_local_save_overwritten_after_the_push_comes_back(self, board):
        """Push clears a change it saved on this board, so the tracker cell is
        its only copy; a writer that read the tracker before the save and
        replaces it after (a re-check sweep, a handoff build, a merge) erased
        it for good. Its receipt puts it back at the next pull."""
        apps = board.career_ops / "data" / "applications.md"
        board.drag("Beta", "Applied")
        before = apps.read_text(encoding="utf-8")                      # the other writer's read
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        apps.write_text(before, encoding="utf-8")                      # ...and its write
        assert board.shown()["Beta"] == ("2", "Evaluated")
        board.cloud(ACME)
        result = state_sync.refresh(board.career_ops)
        assert (result["requeued"], result["kept_statuses"]) == (1, 0)
        assert board.shown()["Beta"] == ("2", "Applied")
        assert data.load_status_overrides(state_sync.SAVED_OVERRIDES_FILE) == {}
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        assert board.shown()["Beta"] == ("2", "Applied")

    def test_a_local_save_comes_back_beside_a_change_pending_on_its_twin(self, board):
        """Two reqs only this board has; Applied saved on R-100, then erased by
        a writer that read the tracker first, while R-200 has a change of its
        own pending. Judged by title, that change counted as R-100's, the
        receipt was skipped and then settled all the same, and R-100's Applied
        was gone."""
        apps = board.career_ops / "data" / "applications.md"
        board.twins()
        before = apps.read_text(encoding="utf-8")
        board.drag_num("2", "Applied")                                 # R-100
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        apps.write_text(before, encoding="utf-8")
        board.drag_num("3", "Interview")                               # R-200
        board.cloud(ACME)
        assert state_sync.refresh(board.career_ops)["requeued"] == 1
        assert board.by_url() == {R100: ("2", "Applied"), R200: ("3", "Interview")}
        assert data.load_status_overrides(state_sync.SAVED_OVERRIDES_FILE) == {}

    def test_and_without_req_ids_too(self, board):
        apps = board.career_ops / "data" / "applications.md"
        apps.write_text(_tracker(ACME, (2, *MERCY, "Evaluated", R100),
                                 (3, *MERCY, "Evaluated", R200)), encoding="utf-8")
        before = apps.read_text(encoding="utf-8")
        board.drag_num("2", "Applied")
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        apps.write_text(before, encoding="utf-8")
        board.drag_num("3", "Interview")
        board.cloud(ACME)
        assert state_sync.refresh(board.career_ops)["requeued"] == 1
        assert board.by_url() == {R100: ("2", "Applied"), R200: ("3", "Interview")}

    def test_a_pushed_entry_comes_back_beside_a_change_pending_on_its_twin(self, board):
        """The same rule for a pushed-overlay entry taken back: a change
        pending on the other req is not this one's."""
        twins = (ACME, (2, *MERCY, "Evaluated", R100), (3, *MERCY, "Evaluated", R200))
        apps = board.career_ops / "data" / "applications.md"
        apps.write_text(_tracker(*twins), encoding="utf-8")
        data.save_status_overrides({"2": "Applied"}, state_sync.PUSHED_OVERRIDES_FILE)
        board.drag_num("3", "Interview")
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        assert state_sync.refresh(board.career_ops)["requeued"] == 1
        assert board.by_url() == {R100: ("3", "Applied"), R200: ("4", "Interview")}
        assert data.load_status_overrides(state_sync.PUSHED_OVERRIDES_FILE) == {}

    def test_an_erased_skip_lift_comes_back(self, board):
        """A by-hand lift of an evaluator Skip (#183) keeps the row's status,
        Evaluated, and is nothing but its Notes mark. Erased by a writer that
        read the tracker first, it passed the receipt check on status alone,
        and the Skip tag came back with nothing pending."""
        apps = board.career_ops / "data" / "applications.md"
        apps.write_text(_tracker(ACME, (2, "Beta", "Analyst", "Evaluated",
                                        "https://x/beta — Decision: Skip")), encoding="utf-8")
        before = apps.read_text(encoding="utf-8")
        rows = board.rows()
        row = next(r for r in rows if r["company"] == "Beta")
        assert row["skip_decided"]
        data.record_row_status(rows, row, "Evaluated",
                               note=data.by_hand_note_for(row["notes"], "Evaluated"))
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        assert not next(r for r in board.rows() if r["company"] == "Beta")["skip_decided"]
        apps.write_text(before, encoding="utf-8")
        board.cloud(ACME)
        assert state_sync.refresh(board.career_ops)["requeued"] == 1
        rows = board.rows()
        data.apply_pending_overlay(rows, data.load_status_overrides())
        assert not next(r for r in rows if r["company"] == "Beta")["skip_decided"]
        assert state_sync.push_pending(board.career_ops)["saved_locally"] == 1
        assert state_sync.refresh(board.career_ops)["requeued"] == 0     # and it stays
        assert not next(r for r in board.rows() if r["company"] == "Beta")["skip_decided"]

    def test_a_local_save_the_pull_sees_is_confirmed(self, board):
        board.drag("Beta", "Applied")
        state_sync.push_pending(board.career_ops)
        assert len(data.load_status_overrides(state_sync.SAVED_OVERRIDES_FILE)) == 1
        board.cloud(ACME)
        assert state_sync.refresh(board.career_ops)["requeued"] == 0
        assert data.load_status_overrides(state_sync.SAVED_OVERRIDES_FILE) == {}
        assert data.load_status_overrides() == {}
        assert board.shown()["Beta"] == ("2", "Applied")

    def test_a_newer_save_supersedes_the_older_receipt(self, board):
        """Saved Applied, then Interview: a receipt for each would put Applied
        back over the Interview the file now holds."""
        board.drag("Beta", "Applied")
        state_sync.push_pending(board.career_ops)
        board.drag("Beta", "Interview")
        state_sync.push_pending(board.career_ops)
        receipts = data.load_status_overrides(state_sync.SAVED_OVERRIDES_FILE)
        assert [data.override_status(v) for v in receipts.values()] == ["Interview"]
        board.cloud(ACME)
        assert state_sync.refresh(board.career_ops)["requeued"] == 0
        assert board.shown()["Beta"] == ("2", "Interview")

    def test_a_local_save_with_no_receipt_stays_pending(self, board, monkeypatch):
        write = data.atomic_write_text

        def full(path, text):
            if Path(path) == state_sync.SAVED_OVERRIDES_FILE:
                raise OSError(28, "No space left on device")
            write(path, text)
        monkeypatch.setattr(data, "atomic_write_text", full)
        board.drag("Beta", "Applied")
        result = state_sync.push_pending(board.career_ops)
        assert (result["saved_locally"], result["save_failed"]) == (0, 1)
        assert [data.override_status(v) for v in data.load_status_overrides().values()] == ["Applied"]

    def test_a_local_save_that_cannot_be_written_stays_pending(self, board, monkeypatch):
        """Reported as a save that failed, not as a change matching no row."""
        board.drag("Beta", "Applied")
        real, apps = data.atomic_write_text, board.career_ops / "data" / "applications.md"

        def full(path, text):
            if Path(path) == apps:
                raise OSError(28, "No space left on device")
            real(path, text)
        monkeypatch.setattr(data, "atomic_write_text", full)
        result = state_sync.push_pending(board.career_ops)
        assert (result["saved_locally"], result["save_failed"], result["unresolved"]) == (0, 1, 0)
        assert [data.override_status(v) for v in data.load_status_overrides().values()] == ["Applied"]
        monkeypatch.setattr(data, "atomic_write_text", real)
        assert board.shown()["Beta"] == ("2", "Applied")

    def test_a_pushed_entry_that_cannot_be_taken_back_leaves_the_tracker_unmerged(
            self, board, monkeypatch):
        """Once the merge has written, the board's row at a pushed entry's
        number IS the cloud's, so no later pull can see the entry is off its
        row: saved best-effort, a failure left it painting Applied on Gamma."""
        data.save_status_overrides({"2": "Applied"}, state_sync.PUSHED_OVERRIDES_FILE)
        apps = board.career_ops / "data" / "applications.md"
        before = apps.read_text(encoding="utf-8")
        write = data.atomic_write_text

        def locked(path, text):
            if Path(path) == state_sync.PUSHED_OVERRIDES_FILE:
                raise PermissionError(13, "the file is open in another program")
            write(path, text)
        monkeypatch.setattr(data, "atomic_write_text", locked)
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.refresh(board.career_ops)
        assert e.value.status == 500 and apps.read_text(encoding="utf-8") == before
        monkeypatch.setattr(data, "atomic_write_text", write)
        state_sync.refresh(board.career_ops)                           # the retry
        assert board.shown() == {"Acme": ("1", "Evaluated"), "Gamma": ("2", "Evaluated"),
                                 "Beta": ("3", "Applied")}
        assert state_sync.load_pushed_overrides() == {}

    def test_a_bare_entry_naming_no_row_is_dropped_before_the_renumber(self, board):
        """Kept to the merge, the bare #3 would name the cloud's new #3."""
        data.save_status_overrides({"3": "Applied"})
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"), (3, "Delta", "Ops", "Evaluated"))
        state_sync.push_pending(board.career_ops)
        assert board.dispatches == [] and data.load_status_overrides() == {}
        assert board.shown()["Delta"] == ("3", "Evaluated")

    def test_an_artifact_without_a_tracker_takes_back_no_pushed_entry(self, board, tmp_path,
                                                                       monkeypatch):
        """With no cloud rows to judge by, every pushed entry would read as off
        its row and go back to pending — and the next Push send it twice."""
        data.save_status_overrides({"1": "Applied"}, state_sync.PUSHED_OVERRIDES_FILE)
        art = tmp_path / "dl-no-tracker" / "pipeline-output-1"
        (art / "reports").mkdir(parents=True)
        monkeypatch.setattr(state_sync.gh, "latest_successful_run", daily_only({"databaseId": 1}))
        monkeypatch.setattr(state_sync.gh, "download_artifact", lambda run_id, dest: art)
        state_sync.refresh(board.career_ops)
        assert state_sync.load_pushed_overrides() == {"1": "Applied"}
        assert data.load_status_overrides() == {}

    def test_a_pushed_entry_rewritten_meanwhile_is_not_taken_back(self, board, monkeypatch):
        """Only an entry still holding the value the pull judged is removed."""
        data.save_status_overrides({"2": "Applied"}, state_sync.PUSHED_OVERRIDES_FILE)
        settle = data.settle_local_saves

        def rewrite_meanwhile(*a):
            data.save_status_overrides({"2": "Rejected"}, state_sync.PUSHED_OVERRIDES_FILE)
            return settle(*a)
        monkeypatch.setattr(data, "settle_local_saves", rewrite_meanwhile)
        board.cloud(ACME, (2, "Gamma", "New", "Evaluated"))
        state_sync.refresh(board.career_ops)
        assert state_sync.load_pushed_overrides() == {"2": "Rejected"}

    def test_legacy_entries_land_on_their_rows_through_a_renumber_and_a_push(self, board):
        """Every shape an older board left in the file: a bare status, a
        note-only by-hand mark (a drag on a re-check-closed row before drags
        carried identity) and an identity without a URL — each kept on its row
        through the renumbering Refresh, and sent as exactly {num: status} /
        {num: {status, note}}."""
        mark = "Set Discarded 2026-11-30 (by hand)"
        (board.career_ops / "data" / "applications.md").write_text(_tracker(
            ACME, (2, "Beta", "Analyst", "Evaluated"), (3, "Delta", "Ops", "Evaluated"),
            (4, "Eps", "QA", "Evaluated")), encoding="utf-8")
        state_sync.CLOUD_TRACKER_FILE.write_text(_tracker(
            ACME, (2, "Beta", "Analyst", "Evaluated")), encoding="utf-8")
        data.save_status_overrides({
            "1": {"status": "Discarded", "company": "", "role": "", "note": mark},
            "2": "Interview",
            "3": {"status": "Discarded", "company": "", "role": "", "note": mark},
            "4": {"status": "Applied", "company": "Eps", "role": "QA"},
        })
        board.cloud(ACME, (2, "Beta", "Analyst", "Evaluated"), (3, "Gamma", "New", "Evaluated"))
        state_sync.refresh(board.career_ops)
        assert board.shown() == {"Acme": ("1", "Discarded"), "Beta": ("2", "Interview"),
                                 "Gamma": ("3", "Evaluated"), "Delta": ("4", "Discarded"),
                                 "Eps": ("5", "Applied")}
        result = state_sync.push_pending(board.career_ops)
        assert (result["pushed"], result["saved_locally"], result["unresolved"]) == (2, 2, 0)
        ((_, fields),) = board.dispatches
        assert nameless(json.loads(fields["status_overrides_json"])) == {
            "1": {"status": "Discarded", "note": mark}, "2": "Interview"}
        rows = {r["company"]: r for r in board.rows()}
        assert rows["Delta"]["status_canonical"] == "Discarded" and mark in rows["Delta"]["notes"]
        assert board.shown()["Eps"] == ("5", "Applied")


class TestAJobPostedAgain:
    """A role the re-check closed, posted again (#328, #316). N is the cloud's
    card for it, evaluated from posting A; B is the job posted again, on the
    same board or the other one."""

    JOB = ("Birch Clinic", "Office Manager")
    A = "https://www.linkedin.com/jobs/view/4100000001"
    B = "https://www.linkedin.com/jobs/view/4200000002"
    B_ELSEWHERE = "https://www.indeed.com/viewjob?jk=cccc3333dddd4444"
    C = "https://www.linkedin.com/jobs/view/4300000003"
    MARK = "Closed 2026-12-01 (liveness re-check: HTTP 404)"

    BY_HAND = {"status": "Discarded", "note": "Set Discarded 2026-12-02 (by hand)"}

    OPEN = (1, *JOB, "Evaluated", f"{A} — APPLY")
    CLOSED = (1, *JOB, "Discarded", f"{A} — APPLY — {MARK}")

    @classmethod
    def reopened(cls, posting=B, before=MARK):
        """N once a daily has evaluated the re-post onto it."""
        return (1, *cls.JOB, "Evaluated", f"{cls.A} — APPLY — {before}. Re-eval 2026-12-20 "
                f"(4.2→4.6): {posting} — APPLY — Reopened 2026-12-20 (re-posted and re-evaluated)")

    @classmethod
    def card(cls, num, posting=B, status="Evaluated", mark=""):
        return (num, *cls.JOB, status, posting + " — APPLY" + mark)

    @classmethod
    def closure(cls, posting=A):
        """The re-check's Discard as it waits for a Push."""
        return data._override_value("Discarded", *cls.JOB, cls.MARK, url=posting)

    @pytest.fixture
    def board(self, tmp_path, monkeypatch):
        """`board(*rows)`: this board's tracker, and by default the last pulled
        cloud one. `refresh` and `push` pull the cloud rows they are given."""
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        apps = co / "data" / "applications.md"
        dispatches, pulls = [], []
        monkeypatch.setattr(state_sync.gh, "trigger_workflow", lambda *a: dispatches.append(a))
        # The day in the mark a Push gives a person's Discard (BY_HAND).
        monkeypatch.setattr(data, "date", type("Day", (date,), {
            "today": classmethod(lambda cls: date(2026, 12, 2))}))

        def pull(rows):
            art = tmp_path / f"dl-{len(pulls)}"
            pulls.append(art)
            (art / "data").mkdir(parents=True)
            (art / "data" / "applications.md").write_text(_tracker(*rows), encoding="utf-8")
            monkeypatch.setattr(state_sync.gh, "latest_successful_run",
                                daily_only({"databaseId": len(pulls)}) if rows else lambda *a, **k: None)
            monkeypatch.setattr(state_sync.gh, "download_artifact", lambda run_id, dest: art)

        class Board:
            tracker = apps

            def __call__(self, *rows, cloud=None):
                apps.write_text(_tracker(*rows), encoding="utf-8")
                state_sync.CLOUD_TRACKER_FILE.parent.mkdir(parents=True, exist_ok=True)
                state_sync.CLOUD_TRACKER_FILE.write_text(_tracker(*(cloud or rows)),
                                                         encoding="utf-8")

            @staticmethod
            def add(*row):
                apps.write_text(apps.read_text(encoding="utf-8")
                                + _tracker(row)[len(HEADER):], encoding="utf-8")

            @staticmethod
            def refresh(*cloud):
                pull(cloud)
                return state_sync.refresh(co)

            @staticmethod
            def push(*cloud):
                """No rows: offline, against the last pulled cloud tracker."""
                pull(cloud)
                return state_sync.push_pending(co)

            @staticmethod
            def drag(num, status):
                rows = data.parse_applications(apps, commutable=())
                state_sync.effective_statuses(rows)
                row = next(r for r in rows if r["num"] == num)
                data.record_row_status(rows, row, status, note=data.by_hand_note_for(
                    row["notes"], status, today="2026-12-02") or None)

            @staticmethod
            def recheck_closes(num):
                data.record_status_changes(apps, [(num, "Discarded", *self.JOB)],
                                           notes={num: self.MARK})

            @staticmethod
            def cards():
                """[(num, status, posting)] as the board shows them."""
                rows = data.parse_applications(apps, commutable=())
                state_sync.effective_statuses(rows)
                return [(r["num"], r["status_canonical"], r["posting_url"]) for r in rows]

            @staticmethod
            def sent():
                return [json.loads(fields["status_overrides_json"]) for _, fields in dispatches]

        return Board()

    # ── D1: two cards, or one ────────────────────────────────────────────────

    @pytest.mark.parametrize("posting", [B, B_ELSEWHERE], ids=["same-board", "other-board"])
    def test_a_refresh_keeps_its_card_beside_the_closed_one(self, board, posting):
        """Folded onto the closed card, the open role left the board with its
        score and report, and nothing said so."""
        board(self.CLOSED, self.card(5, posting), cloud=[self.CLOSED])
        result = board.refresh(self.CLOSED)
        assert board.cards() == [("1", "Discarded", self.A), ("2", "Evaluated", posting)]
        assert "taken_off" not in result

    @pytest.mark.parametrize("posting", [B, B_ELSEWHERE], ids=["same-board", "other-board"])
    def test_a_push_keeps_applied_on_it_and_sends_nothing_for_the_old_one(self, board, posting):
        board(self.CLOSED, self.card(5, posting), cloud=[self.CLOSED])
        board.drag("5", "Applied")
        result = board.push(self.CLOSED)
        assert (result["pushed"], result["saved_locally"], board.sent()) == (0, 1, [])
        assert board.cards() == [("1", "Discarded", self.A), ("2", "Applied", posting)]

    @pytest.mark.parametrize("found, num", [("new", "2"), ("old", "1")])
    def test_applied_follows_the_posting_into_the_cloud(self, board, found, num):
        """The cloud's row wins once it has the posting, as a row of its own or
        on the reopened one, and the Applied set here goes with it: here this
        board's copy of the reopened card was the same role too, and between
        two the status went on neither."""
        board(self.CLOSED, self.card(5), cloud=[self.CLOSED])
        board.drag("5", "Applied")
        board.push(self.CLOSED)
        cloud = [self.CLOSED, self.card(2)] if found == "new" else [self.reopened()]
        assert board.refresh(*cloud)["kept_statuses"] == 1
        assert board.cards()[-1] == (num, "Applied", self.B) and len(board.cards()) == len(cloud)
        board.push(*cloud)
        (sent,) = board.sent()
        assert {k: data.override_status(v) for k, v in sent.items()} == {num: "Applied"}

    def test_and_onto_the_clouds_card_for_a_third_posting(self, board):
        """The job is up a third time and the cloud reopened its card with
        that one. One card is kept, the cloud's: the Applied goes to it, or the
        role is offered again."""
        third = "https://www.linkedin.com/jobs/view/4300000003"
        board(self.CLOSED, self.card(5), cloud=[self.CLOSED])
        board.drag("5", "Applied")
        board.push(self.CLOSED)
        result = board.refresh(self.reopened(third))
        assert board.cards() == [("1", "Applied", third)]
        assert result["kept_statuses"] == 1 and "Birch Clinic" in result["taken_off"]

    def test_and_past_a_pushed_discard_the_cloud_has_taken(self, board):
        """The Discard pushed for the old posting is finished, so it says
        nothing against the status of the card added for the new one."""
        board(self.OPEN)
        data.save_status_overrides({"1": self.closure()})
        board.push(self.OPEN)
        board.add(*self.card(5, status="Applied"))
        assert board.refresh(self.reopened())["kept_statuses"] == 1
        assert board.cards() == [("1", "Applied", self.B)]

    def test_a_card_the_recheck_here_closed_stays_beside_the_new_posting(self, board):
        board(self.card(5, self.A, "Discarded", f" — {self.MARK}"), cloud=[ACME])
        board.refresh(self.card(1))
        assert board.cards() == [("1", "Evaluated", self.B), ("2", "Discarded", self.A)]

    @pytest.mark.parametrize("mine", [
        (5, *JOB, "Evaluated", f"{A} — APPLY"),
        (5, *JOB, "Evaluated", f"{A}?trk=public_jobs — APPLY"),
        (5, *JOB, "Evaluated", "APPLY"),
        (5, *JOB, "Applied", "APPLY"),
        (5, *JOB, "Discarded", f"{B} — APPLY — {MARK}"),
    ], ids=["same-link", "tracking-parameter", "no-link", "no-link-applied", "both-closed"])
    def test_guard_one_card_for_a_posting_the_cloud_closed(self, board, mine):
        """Guard, as on main: this board still shows what the cloud closed, or
        has nothing to tell the two apart by, so no second card appears."""
        board(mine, cloud=[ACME])
        board.refresh(self.CLOSED)
        assert [(num, posting) for num, _, posting in board.cards()] == [("1", self.A)]

    def test_guard_one_card_where_the_cloud_read_this_posting_before(self, board):
        """Guard, as on main: the cloud evaluated B, then a third posting, and
        closed that one. B is in its Notes, so its card is this board's."""
        third = "https://www.linkedin.com/jobs/view/4300000003"
        _, *job, _, notes = self.reopened()
        cloud = (1, *job, "Discarded", f"{notes}. Re-eval 2026-12-22 (4.6→4.5): {third} — APPLY"
                 f" — {self.MARK.replace('12-01', '12-23')}")
        board(self.card(5), cloud=[ACME])
        board.refresh(cloud)
        assert board.cards() == [("1", "Discarded", third)]

    # ── D2: a pull names the card it takes off ───────────────────────────────

    @pytest.mark.parametrize("how", ["refresh", "push"])
    def test_a_pull_names_a_card_it_takes_off_the_board(self, board, capsys, how):
        """The cloud's card is open, so one is kept; the other left the board
        without a word."""
        board(self.OPEN, self.card(5), (6, "Acme", "Eng", "Evaluated"), cloud=[self.OPEN])
        board.drag("6", "Interview")
        result = getattr(board, how)(self.OPEN)
        assert self.B not in [posting for *_, posting in board.cards()]
        assert result["taken_off"].startswith("Only one card is kept for a job, so the cloud's card "
                                              "for Birch Clinic — Office Manager replaced yours")
        logged = [line for line in capsys.readouterr().out.splitlines() if " off the board" in line]
        assert len(logged) == 1 and self.B in logged[0] and "reports/005-x.md" in logged[0]

    def test_it_says_a_status_that_went_with_the_card(self, board):
        """Applied on B, then the job posted a third time and evaluated here
        and in the cloud. The cloud's card is this board's own for C, still
        Evaluated, so nothing says the Applied belongs on it."""
        board(self.card(5, status="Applied"), self.card(6, self.C), cloud=[ACME])
        said = board.refresh(self.card(1, self.C))["taken_off"]
        assert board.cards() == [("1", "Evaluated", self.C)]
        assert "Birch Clinic — Office Manager (yours said Applied) replaced yours" in said

    def test_it_names_three_and_counts_the_rest(self, board):
        jobs = [(f"Co{i}", "Nurse") for i in range(5)]
        cloud = [(i + 1, *job, "Applied", f"https://www.linkedin.com/jobs/view/51{i}")
                 for i, job in enumerate(jobs)]
        board(*[(i + 1, *job, "Evaluated", f"https://www.linkedin.com/jobs/view/52{i}")
                for i, job in enumerate(jobs)], cloud=[ACME])
        said = board.refresh(*cloud)["taken_off"]
        assert "cards for Co0 — Nurse; Co1 — Nurse; Co2 — Nurse; and 2 more replaced yours" in said

    @pytest.mark.parametrize("ahead, gone, status", [(["pending"], None, 409),
                                                     ([], "gh: HTTP 500", 502)],
                             ids=["refused", "failed"])
    def test_a_push_that_sends_nothing_still_names_it(self, board, monkeypatch, ahead, gone, status):
        """The pull before it has taken the card off all the same, and this
        message is the only word of it."""
        board(self.OPEN, self.card(5), (6, "Acme", "Eng", "Evaluated"), cloud=[self.OPEN])
        board.drag("6", "Interview")
        monkeypatch.setattr(state_sync.gh, "recent_runs", lambda *a, **k: [
            _gh_run(state_sync.EDIT_WORKFLOW, status) for status in ahead])

        def fail(*_a):
            raise state_sync.gh.GhError(gone)
        if gone:
            monkeypatch.setattr(state_sync.gh, "trigger_workflow", fail)
        with pytest.raises(state_sync.SyncError) as e:
            board.push(self.OPEN, (2, "Acme", "Eng", "Evaluated"))
        assert e.value.status == status and "Birch Clinic — Office Manager" in e.value.detail
        assert "replaced yours" in e.value.detail

    def test_guard_a_card_nobody_would_miss_is_not_named(self, board):
        """Guard: the cloud has the posting, or the re-check had closed it."""
        board(self.card(5, self.B, "Discarded", f" — {self.MARK}"), (6, *MERCY, "Evaluated", R100),
              cloud=[ACME])
        result = board.refresh(self.CLOSED, (2, *MERCY, "Evaluated", R100))
        assert "taken_off" not in result

    # ── D3: a pushed change is finished once its mark arrives ────────────────

    def test_a_pushed_discard_ends_where_the_cloud_reopened_the_role(self, board):
        """Shown until the status matched, it never did: the board held the
        role at Discarded for good, and offered it to nobody (#316)."""
        board(self.OPEN)
        data.save_status_overrides({"1": self.closure()})
        board.push(self.OPEN)
        assert [nameless(p) for p in board.sent()] == [{"1": {"status": "Discarded", "note": self.MARK, "url": self.A}}]
        board.refresh(self.OPEN)                              # results from before the change
        assert board.cards() == [("1", "Discarded", self.A)]
        board.refresh(self.reopened())
        assert board.cards() == [("1", "Evaluated", self.B)]
        assert state_sync.load_pushed_overrides() == {}

    def test_a_pushed_move_back_ends_where_the_cloud_closed_it_again(self, board):
        board(self.CLOSED)
        board.drag("1", "Evaluated")
        board.push(self.CLOSED)
        assert board.cards() == [("1", "Evaluated", self.A)]
        lifted = "Set Evaluated 2026-12-02 (by hand)"
        board.refresh((1, *self.JOB, "Discarded", f"{self.A} — APPLY — {self.MARK} — {lifted} — "
                       "Closed 2026-12-03 (liveness re-check: HTTP 410)"))
        assert board.cards() == [("1", "Discarded", self.A)]
        assert state_sync.load_pushed_overrides() == {}

    def test_guard_a_mark_that_never_arrives_holds_no_status(self, board):
        """Guard: the cloud took the status and not the mark. The entry is done
        when the statuses match, and a later one is shown."""
        board(self.OPEN)
        data.save_status_overrides({"1": self.closure()})
        board.push(self.OPEN)
        board.refresh((1, *self.JOB, "Discarded", f"{self.A} — APPLY"))
        assert board.cards() == [("1", "Discarded", self.A)]
        assert state_sync.load_pushed_overrides() == {}

    def test_a_mark_the_cloud_already_had_is_no_sign_of_arrival(self, board):
        """Applied, back to Evaluated and Applied again in one day: the second
        Applied carries the first one's mark, which the cloud row holds."""
        mark = "Set Applied 2026-12-02 (by hand)"
        row = (1, *self.JOB, "Discarded", f"{self.A} — APPLY — {mark} — {self.MARK}")
        board(row)
        board.drag("1", "Applied")
        board.push(row)
        assert state_sync.load_pushed_overrides() == {"1": "Applied"}
        assert board.cards() == [("1", "Applied", self.A)]
        board.refresh((1, *self.JOB, "Applied", row[-1]))
        assert board.cards() == [("1", "Applied", self.A)]
        assert state_sync.load_pushed_overrides() == {}

    def test_a_discard_pushed_before_the_update_ends_with_the_reopening(self, board):
        """The version before kept a pushed Discard as the bare word, mark and
        all, so nothing told the re-check's from a person's: it hid the role
        the cloud had reopened until someone dragged the card."""
        board(self.OPEN)
        data.save_status_overrides({"1": "Discarded"}, state_sync.PUSHED_OVERRIDES_FILE)
        assert board.cards() == [("1", "Discarded", self.A)]
        board.refresh(self.reopened())
        assert board.cards() == [("1", "Evaluated", self.B)]
        assert state_sync.load_pushed_overrides() == {}

    @pytest.mark.parametrize("entry, cloud, shown", [
        ("Applied", OPEN, "Applied"),
        ("Discarded", CLOSED, "Discarded"),
        ({"status": "Applied", "note": "Set Applied 2026-12-02 (by hand)"}, CLOSED, "Applied"),
    ], ids=["bare", "bare-arrived", "by-hand"])
    def test_guard_a_pushed_file_from_before_still_reads(self, board, entry, cloud, shown):
        """Guard: the shapes an older board left in pushed-overrides.json."""
        board(cloud)
        data.save_status_overrides({"1": entry}, state_sync.PUSHED_OVERRIDES_FILE)
        board.refresh(cloud)
        assert board.cards() == [("1", shown, self.A)]

    # ── D4: the re-check's Discard is about one posting ──────────────────────

    def test_a_waiting_discard_does_not_hide_the_role_posted_again(self, board, capsys):
        """The re-check here closed A, nobody pushed, and the daily evaluated
        B: the open role read Discarded, and the next Push closed it in the
        cloud as well."""
        board(self.OPEN)
        data.save_status_overrides({"1": self.closure()})
        board.refresh(self.reopened(before="weak on Excel"))
        assert board.cards() == [("1", "Evaluated", self.B)]
        assert data.load_status_overrides() == {}
        assert "dropped a waiting Discarded on Birch Clinic — Office Manager" in capsys.readouterr().out

    def test_nor_does_a_pushed_one_the_daily_ran_before(self, board):
        """Sent while a daily that had already read the tracker was evaluating
        B: its results hold neither the mark nor the posting it is about."""
        board(self.OPEN)
        data.save_status_overrides({"1": self.closure()})
        board.push(self.OPEN)
        board.refresh(self.reopened(before="weak on Excel"))
        assert board.cards() == [("1", "Evaluated", self.B)]
        assert state_sync.load_pushed_overrides() == {} == data.load_status_overrides()

    def test_a_push_carries_no_more_than_github_takes(self, board):
        """GitHub refuses a dispatch over 65,535 characters, and a Discard goes
        with its mark and its link: a few hundred made every Push fail, with
        nothing on the board to make it smaller."""
        rows = [(i, f"Birch Clinic {i}", "Office Manager", "Evaluated",
                 f"https://www.linkedin.com/jobs/view/{4100000000 + i}") for i in range(1, 501)]
        jobs = {str(num): (company, role) for num, company, role, *_ in rows}
        board(*rows)
        data.record_status_changes(board.tracker, [(n, "Discarded", *j) for n, j in jobs.items()],
                                   notes=dict.fromkeys(jobs, self.MARK))
        first = board.push(*rows)
        assert first["left"] == len(data.load_status_overrides()) == 500 - first["pushed"] > 0
        assert {status for _, status, _ in board.cards()} == {"Discarded"}
        assert "left" not in board.push(*rows)
        assert data.load_status_overrides() == {}
        assert all(len(json.dumps({"inputs": {"status_overrides_json": json.dumps(sent)}})) < 65_535
                   for sent in board.sent())
        assert sorted(num for sent in board.sent() for num in sent) == sorted(jobs)

    @pytest.mark.parametrize("online", [True, False], ids=["online", "offline"])
    def test_nor_is_it_sent(self, board, online, capsys):
        now = self.reopened(before="weak on Excel")
        board(now)
        data.save_status_overrides({"1": self.closure()})
        assert board.cards() == [("1", "Evaluated", self.B)]
        board.push(*([now] if online else []))
        assert board.sent() == [] and data.load_status_overrides() == {}
        assert board.cards() == [("1", "Evaluated", self.B)]
        assert "[sync] dropped a" in capsys.readouterr().out

    def test_guard_it_waits_while_the_cloud_is_on_that_posting(self, board):
        board(self.OPEN)
        data.save_status_overrides({"1": self.closure()})
        board.refresh(self.OPEN)
        assert board.cards() == [("1", "Discarded", self.A)]
        assert data.load_status_overrides() == {"1": self.closure()}

    def test_guard_a_persons_discard_is_about_the_role(self, board):
        """Guard: with a by-hand mark, or none, it stays on the card whatever
        posting the cloud has evaluated since, and Push sends it."""
        for start, now in ((self.OPEN, self.reopened(before="weak on Excel")),
                           (self.CLOSED, self.reopened())):
            board(start)
            data.save_status_overrides({})
            board.drag("1", "Interview")                 # so that Discarded is a change
            board.drag("1", "Discarded")
            board.refresh(now)
            assert board.cards() == [("1", "Discarded", self.B)]
            assert board.push(now)["pushed"] == 1
            data.save_status_overrides({}, state_sync.PUSHED_OVERRIDES_FILE)

    # ── Two cards of one job, each with a change of its own ──────────────────

    REOPENING = "Reopened 2026-12-02 (re-posted and re-evaluated)"

    @classmethod
    def change(cls, status, posting, note=None):
        """A change waiting for a Push, set on the card of `posting`."""
        return data._override_value(status, *cls.JOB, note, url=posting)

    @classmethod
    def moved(cls, num, status, *postings, mark=""):
        """A card evaluated from each of `postings` in turn, the last one now."""
        first, *rest = postings
        return (num, *cls.JOB, status, f"{first} — APPLY" + "".join(
            f". Re-eval 2026-12-0{n + 2} (4→4.2): {posting} — APPLY"
            for n, posting in enumerate(rest)) + mark)

    @pytest.mark.parametrize("pushed", [False, True], ids=["waiting", "pushed"])
    def test_a_card_closed_here_and_not_in_the_cloud_yet_is_closed(self, board, pushed):
        """The re-check here closed A and the cloud's results do not say so
        yet. Read as the files have it, that card was open, so the one for the
        job posted again was taken off for it."""
        board(self.OPEN)
        data.save_status_overrides({"1": self.closure()})
        if pushed:
            board.push(self.OPEN)
        board.add(*self.card(5))
        assert "taken_off" not in board.refresh(self.OPEN)
        assert board.cards() == [("1", "Discarded", self.A), ("2", "Evaluated", self.B)]

    def test_a_status_taken_back_since_a_push_does_not_return(self, board, monkeypatch):
        """Applied pushed, taken back, and the card closed by the re-check
        here. That Discard is about A alone, so once a merge moved the card on
        to B it was passed over, and the Applied before it counted again. This
        is what a merge here asks before it reopens a card: it left the open
        role unopened, at a status nobody meant."""
        monkeypatch.setenv("CAREER_OPS_PATH", str(board.tracker.parent.parent))
        board(self.OPEN)
        board.drag("1", "Applied")
        board.push(self.OPEN)
        assert state_sync.statuses_set_on_the_board(board.tracker) == {"1": "Applied"}
        board.drag("1", "Evaluated")
        board.recheck_closes("1")
        board(self.moved(1, "Evaluated", self.A, self.B), cloud=[self.OPEN])
        assert state_sync.statuses_set_on_the_board(board.tracker) == {}

    def test_a_discard_by_hand_of_a_card_the_cloud_closed_says_so(self, board):
        """The card was open here, so the Discard has no mark; on the cloud's
        row, closed since, it read as the re-check's, and the next evaluation
        put a job the person had turned down back to Evaluated."""
        board(self.OPEN)
        board.drag("1", "Discarded")
        board.push(self.CLOSED)
        ((num, sent),) = board.sent()[0].items()
        assert num == "1" and sent["status"] == "Discarded" and "(by hand)" in sent["note"]

    def test_a_discard_by_hand_has_not_arrived_with_the_rechecks_own(self, board, monkeypatch):
        """The Push waited behind a daily whose re-check closed the card. That
        Discard was taken for the person's, so a job they had turned down was
        open to the next posting."""
        monkeypatch.setenv("CAREER_OPS_PATH", str(board.tracker.parent.parent))
        board(self.OPEN)
        board.drag("1", "Discarded")
        board.push(self.OPEN)
        assert [nameless(p) for p in board.sent()] == [{"1": self.BY_HAND}]
        board.refresh(self.CLOSED)
        assert board.cards() == [("1", "Discarded", self.A)]
        assert state_sync.statuses_set_on_the_board(board.tracker) == {"1": "Discarded"}

    def test_and_has_once_the_clouds_card_says_so(self, board):
        board(self.OPEN)
        board.drag("1", "Discarded")
        board.push(self.OPEN)
        landed, count = data.apply_cloud_overrides(_tracker(self.CLOSED), board.sent()[0])
        (row,) = data.parse_applications_text(landed)
        assert count == 1 and not data.closed_by_recheck(row["notes"])
        board.refresh((1, *self.JOB, "Discarded", row["notes"]))
        assert board.cards() == [("1", "Discarded", self.A)]
        assert state_sync.load_pushed_overrides() == {}

    def test_a_merges_reopening_does_not_undo_a_discard_beside_it(self, board):
        """The merge here moved the card on to B and reopened it, and the cloud
        closed A's: two cards. Discarded for good, A's is the one kept."""
        board(self.CLOSED, self.moved(2, "Evaluated", self.A, self.B), cloud=[self.CLOSED])
        data.save_status_overrides({"1": self.change("Evaluated", self.B, self.REOPENING)})
        board.drag("1", "Discarded")
        assert set(data.load_status_overrides()) == {"1", "1~1"}
        board.push(self.CLOSED)
        assert board.cards() == [("1", "Discarded", self.A)]
        assert [data.override_status(v) for v in board.sent()[0].values()] == ["Discarded"]

    def test_nor_once_the_daily_has_reopened_it(self, board):
        """The same, with the cloud's card on B by the time of the Push: both
        changes were for it, and the reopening went out last."""
        board(self.CLOSED, self.moved(2, "Evaluated", self.A, self.B), cloud=[self.CLOSED])
        data.save_status_overrides({"1": self.change("Evaluated", self.B, self.REOPENING)})
        board.drag("1", "Discarded")
        board.push(self.reopened())
        assert board.cards() == [("1", "Discarded", self.B)]
        assert [data.override_status(v) for v in board.sent()[0].values()] == ["Discarded"]

    def test_of_two_answers_the_later_one_on_the_card_that_grew_from_it(self, board):
        """Guard, as on main. Rejected on A's card, then Discarded on the one
        that went from C to B; the cloud's went from A to C."""
        board(self.OPEN, self.moved(2, "Evaluated", self.C, self.B), cloud=[self.OPEN])
        board.drag("1", "Rejected")
        board.drag("2", "Discarded")
        board.push(self.moved(1, "Evaluated", self.A, self.C))
        assert board.cards() == [("1", "Discarded", self.C)]
        assert [nameless(p) for p in board.sent()] == [{"1": self.BY_HAND}]

    def test_a_merges_reopening_does_not_undo_applied_on_the_clouds_card(self, board):
        """This board's card moved on to B and was reopened; the person had set
        the cloud's card, still on A, to Applied. By the title alone the
        reopening went onto it, and Push took the Applied back in the cloud."""
        applied = (1, *self.JOB, "Applied", f"{self.A} — APPLY")
        board(applied, self.card(5), cloud=[applied])
        data.save_status_overrides({"5": self.change("Evaluated", self.B, self.REOPENING)})
        board.push(applied)
        assert board.cards() == [("1", "Applied", self.A)]
        assert board.sent() == [] and data.load_status_overrides() == {}

    @pytest.mark.parametrize("cloud", [
        [(1, *JOB, "Evaluated", A), (2, *JOB, "Evaluated", C)],
        [CLOSED, (2, *JOB, "Evaluated", C)],
    ], ids=["two-open", "one-open"])
    def test_a_merges_reopening_ends_with_its_card(self, board, cloud):
        """It says no more than that its own card is open. It waited for good
        where the title names two cards, and where it named one it stood in
        the way of the Discard set here on the card for that posting."""
        board(self.moved(1, "Evaluated", self.A, self.B), self.card(6, self.C, "Discarded"),
              cloud=[self.CLOSED])
        data.save_status_overrides({"1": self.change("Evaluated", self.B, self.REOPENING)})
        board.refresh(*cloud)
        assert board.cards()[1] == ("2", "Discarded", self.C)
        assert "Reopened" not in json.dumps(data.load_status_overrides())

    @pytest.mark.parametrize("applied", ["waiting", "in-the-cloud"])
    def test_nor_does_a_change_on_a_card_taken_off_for_it(self, board, applied):
        """Applied is on A's card and Evaluated waits on B's, which is taken
        off: placed by its title it was the newer word on A."""
        cloud = self.OPEN if applied == "waiting" else (1, *self.JOB, "Applied", self.A)
        board(cloud, self.card(5), cloud=[cloud])
        if applied == "waiting":
            board.drag("1", "Applied")
        data.save_status_overrides({**data.load_status_overrides(),
                                    "5": self.change("Evaluated", self.B)})
        board.push(cloud)
        assert board.cards() == [("1", "Applied", self.A)]
        assert [nameless(p) for p in board.sent()] == ([{"1": "Applied"}] if applied == "waiting" else [])

    @pytest.mark.parametrize("press", ["refresh", "push"])
    @pytest.mark.parametrize("old, new", [("Discarded", "Applied"), ("Rejected", "Applied"),
                                          ("Applied", "Discarded")])
    def test_guard_of_two_answers_the_newer_counts(self, board, old, new, press):
        """Guard, as on main. The person tidies the old card away, then marks the
        one they added for the job posted again: one card is kept, the cloud's,
        and what they said last is on it. An Applied dropped here was gone."""
        board(self.OPEN, self.card(5), cloud=[self.OPEN])
        board.drag("1", old)
        board.drag("5", new)
        getattr(board, press)(self.OPEN)
        assert board.cards() == [("1", new, self.A)]

    @pytest.mark.parametrize("cloud", [None, B, C], ids=["still-closed", "reopened", "third-posting"])
    def test_the_old_card_set_back_leaves_applied_on_the_new_one(self, board, cloud):
        """Applied is on the card added for the job posted again, and the person
        moves the old, closed card back to Evaluated. That makes the two one
        job, so one card is kept, and the Applied was on the one taken off: the
        kept card said Evaluated, and they might apply twice."""
        board(self.CLOSED, self.card(5), cloud=[self.CLOSED])
        board.drag("5", "Applied")
        board.push(self.CLOSED)
        board.drag("1", "Evaluated")
        board.refresh(self.reopened(cloud) if cloud else self.CLOSED)
        assert board.cards() == [("1", "Applied", cloud or self.A)]

    @pytest.mark.parametrize("own", [False, True], ids=["another-card", "its-own"])
    def test_guard_applied_taken_back_stays_so(self, board, own):
        """Guard: set back on the Applied card itself, before or after the cloud
        has another card for the job, it is the newer word."""
        board((1, *self.JOB, "Applied", self.A) if own else self.CLOSED,
              *([] if own else [self.card(5, status="Applied")]), cloud=[self.CLOSED])
        board.drag("1" if own else "5", "Evaluated")
        board.refresh(self.OPEN if own else self.reopened())
        assert board.cards() == [("1", "Evaluated", self.A if own else self.B)]

    def test_nor_does_the_rechecks_discard_of_it(self, board):
        """The cloud's card holds both postings: Applied was set on A, and the
        re-check here closed B's own card, which the merge folds into it."""
        both = self.moved(1, "Evaluated", self.A, self.B)
        board(self.CLOSED, self.card(5), cloud=[self.CLOSED])
        board.drag("1", "Applied")
        data.save_status_overrides({**data.load_status_overrides(), "5": self.closure(self.B)})
        board.refresh(both)
        assert board.cards() == [("1", "Applied", self.B)]

    def test_guard_applied_on_a_card_taken_off_goes_to_the_one_kept(self, board):
        """Guard, as on main: with nothing else waiting for the cloud's card."""
        board(self.OPEN, self.card(5), cloud=[self.OPEN])
        board.drag("5", "Applied")
        board.push(self.OPEN)
        assert [nameless(p) for p in board.sent()] == [{"1": "Applied"}]

    def test_guard_a_card_dropped_and_answered_in_one_pull_leaves_no_copy(self, board):
        """Guard, as on main. The re-check's Discard of A is dropped by the pull that keeps the
        person's Applied on it. Asked again after that, the merge read A's card
        another way and left a second one, Discarded, on the board."""
        board((1, *self.JOB, "Discarded", self.CLOSED[-1]), self.card(5), cloud=[ACME])
        board.drag("1", "Applied")
        board.drag("5", "Applied")
        board.refresh(self.card(1))
        assert board.cards() == [("1", "Applied", self.B)]

    def test_the_rechecks_discard_makes_way_for_a_newer_one_by_hand(self, board):
        """Guard, as on main. Set back to Evaluated on A's card, which the
        re-check then closed, and Discarded on B's: the cloud's card is on B."""
        board(self.OPEN, self.card(5), cloud=[self.OPEN])
        data.save_status_overrides({"1": self.change("Evaluated", self.A)})
        board.recheck_closes("1")
        board.drag("5", "Discarded")
        board.push(self.reopened())
        assert [nameless(p) for p in board.sent()] == [{"1": self.BY_HAND}]
        assert board.cards() == [("1", "Discarded", self.B)]

    def test_and_for_one_saved_on_the_card_kept(self, board):
        """The same, with Applied saved on the card for C, which only this
        board had until the cloud's own card moved on to C."""
        board(self.OPEN)
        data.save_status_overrides({"1": self.change("Evaluated", self.A)})
        board.recheck_closes("1")
        board(self.moved(1, "Evaluated", self.A, self.B),
              self.card(3, self.C, status="Applied"), cloud=[self.OPEN])
        board.push(self.moved(1, "Evaluated", self.A, self.C))
        assert board.cards() == [("1", "Applied", self.C)]
        assert [nameless(p) for p in board.sent()] == [{"1": "Applied"}]

    def test_and_is_saved_with_its_own_card_beside_the_clouds_closed_one(self, board):
        """By the title it landed on the card for the job posted again, over
        Applied."""
        board(self.moved(1, "Evaluated", self.A, self.B), self.card(3, self.C), cloud=[self.CLOSED])
        data.save_status_overrides({"1": self.change("Evaluated", self.B)})
        board.recheck_closes("1")
        board.drag("3", "Applied")
        board.push(self.CLOSED)
        assert board.sent() == []
        assert [(status, url) for _, status, url in board.cards()] == [
            ("Discarded", self.A), ("Applied", self.C)]

    def test_the_recheck_never_replaces_a_status_the_person_set(self, board):
        """Applied set while a re-check that had read the card as Evaluated ran."""
        board(self.OPEN)
        board.drag("1", "Applied")
        board.recheck_closes("1")
        assert board.cards() == [("1", "Applied", self.A)]
        board.drag("1", "Evaluated")            # taken back: open or closed is the re-check's to say
        board.recheck_closes("1")
        assert board.cards() == [("1", "Discarded", self.A)]

    # ── A status goes where its card went ────────────────────────────────────

    def test_a_discard_by_hand_is_carried_over_the_rechecks(self, board):
        """The last pulled results had the old posting Discarded by the
        re-check: that is no copy of the Discard set here on the new one."""
        board(self.CLOSED, self.card(5), cloud=[self.CLOSED])
        board.drag("5", "Discarded")
        board.push(self.CLOSED)
        assert board.refresh(self.reopened())["kept_statuses"] == 1
        assert board.cards() == [("1", "Discarded", self.B)]

    def test_and_over_one_the_cloud_had_on_another_card(self, board):
        """A was Discarded by hand and pushed, set back, and closed by the
        re-check: the Discard last pulled was A's, and says nothing about the
        one set on B."""
        board(self.CLOSED, self.card(5, status="Discarded"),
              cloud=[(1, *self.JOB, "Discarded", f"{self.A} — APPLY")])
        assert board.refresh(self.CLOSED, self.card(2))["kept_statuses"] == 1
        assert board.cards() == [("1", "Discarded", self.A), ("2", "Discarded", self.B)]

    def test_a_status_is_carried_past_another_card_of_the_title(self, board):
        """Two cards here, and only one of them ever had the cloud's posting."""
        board(self.CLOSED, self.moved(5, "Rejected", self.A, self.B), self.card(6, self.C),
              cloud=[self.CLOSED])
        assert board.refresh((1, *self.JOB, "Evaluated", f"{self.A} — APPLY"))["kept_statuses"] == 1
        assert board.cards() == [("1", "Rejected", self.A)]

    def test_of_two_cards_the_one_that_grew_from_the_clouds(self, board):
        """Neither card here has the cloud's new posting, and one of them was
        the cloud's card before it moved on."""
        board(self.moved(1, "Applied", self.A, self.C), self.card(5), cloud=[self.CLOSED])
        assert board.refresh(self.moved(1, "Evaluated", self.A, self.B_ELSEWHERE))["kept_statuses"] == 1
        assert board.cards() == [("1", "Applied", self.B_ELSEWHERE)]

    def test_applied_goes_back_to_the_closed_card_it_grew_from(self, board):
        """The card moved on to B here and was set to Applied, and C has one of
        its own. The cloud has A's card closed and one for C, so B's is taken
        off; its Applied belongs on A's, not nowhere."""
        board(self.moved(1, "Applied", self.A, self.B), self.card(6, self.C), cloud=[self.OPEN])
        board.refresh(self.CLOSED, self.card(2, self.C))
        assert board.cards() == [("1", "Applied", self.A), ("2", "Evaluated", self.C)]

    def test_guard_a_saved_status_is_carried_beside_a_change_on_the_new_card(self, board):
        """Guard, as on main. Applied is saved on A's card and waits on B's. By its title the
        waiting one counted as A's too, so the saved one was not carried."""
        board((1, *self.JOB, "Applied", f"{self.A} — APPLY"), self.card(5), cloud=[ACME])
        data.save_status_overrides({"5": self.change("Applied", self.B)})
        board.refresh(self.CLOSED)
        assert ("1", "Applied", self.A) in board.cards()

    def test_the_same_mark_twice_in_a_day_ends_with_the_second(self, board):
        """Closed, lifted by hand and closed again, all in one day: the second
        Discard is finished once the cloud has evaluated the job posted again,
        and hides nothing."""
        lifted = f"{self.CLOSED[-1]} — Set Evaluated 2026-12-01 (by hand)"
        board((1, *self.JOB, "Evaluated", lifted))
        board.recheck_closes("1")
        board.push((1, *self.JOB, "Evaluated", lifted))
        board.refresh(self.reopened(before=f"{lifted[len(self.A) + 11:]} — {self.MARK}"))
        assert board.cards() == [("1", "Evaluated", self.B)]
        assert state_sync.load_pushed_overrides() == {}


class TestOneSyncAtATime:
    """A Push now writes Status cells of its own and clears the overrides it
    wrote, so a Refresh merging from a tracker read before that write would
    lose the only copy; and both wipe the one UI_CACHE."""

    def test_a_refresh_while_another_runs_is_a_409(self, career_ops, offline):
        state_sync._sync_lock.acquire()
        try:
            with pytest.raises(state_sync.SyncError) as e:
                state_sync.refresh(career_ops)
        finally:
            state_sync._sync_lock.release()
        assert e.value.status == 409 and e.value.detail == state_sync.SYNC_BUSY

    def test_another_process_holding_it_is_a_409(self, career_ops, offline, pulled):
        import time
        data.record_status_override("1", "Applied")
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            state_sync.SYNC_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
            state_sync.SYNC_LOCK_FILE.write_text(f"{live.pid} {time.time()}", encoding="utf-8")
            with pytest.raises(state_sync.SyncError) as e:
                state_sync.push_pending(career_ops)
        finally:
            live.kill()
            live.wait()
        assert e.value.status == 409
        assert offline == [] and data.load_status_overrides() == {"1": "Applied"}

    def test_a_lock_file_that_cannot_be_written_is_no_refusal(self, career_ops, offline, pulled,
                                                              monkeypatch):
        def unwritable(*a, **k):
            raise PermissionError(13, "read-only .ui-cache")
        monkeypatch.setattr(state_sync, "acquire_process_lock", unwritable)
        data.record_status_override("1", "Applied")
        assert state_sync.push_pending(career_ops)["pushed"] == 1

    def test_it_is_released_after_a_sync(self, career_ops, offline, pulled):
        data.record_status_override("1", "Applied")
        state_sync.push_pending(career_ops)
        assert not state_sync.SYNC_LOCK_FILE.exists()
        assert state_sync._sync_lock.acquire(blocking=False)
        state_sync._sync_lock.release()


# ── Report backfill from Export Reports ──────────────────────────────────────

def _days_ago(days: float) -> str:
    """A run's createdAt as gh prints it, `days` before now."""
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


GAMMA = (2, "Gamma", "New", "Evaluated")
DELTA = (3, "Delta", "Ops", "Evaluated")


class TestReportBackfill:
    """The daily artifact carries only the reports its own run minted (#129),
    so an install that started pulling mid-history has every row and few of
    the reports behind them. Refresh fills those in from the newest Export
    Reports run, and only those."""

    @pytest.fixture
    def copy_(self, tmp_path, monkeypatch):
        """A board whose tracker and the cloud's are Acme, Gamma and Delta,
        linking reports/001-x.md … 003-x.md, of which it has only Acme's. The
        copy has one Export Reports run, #55, a day old; `export(name, text)`
        puts a file in its artifact. `calls` records what was asked of gh."""
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "reports").mkdir()
        tracker = _tracker(ACME, GAMMA, DELTA)
        (co / "data" / "applications.md").write_text(tracker, encoding="utf-8")
        (co / "reports" / "001-x.md").write_text("Acme, as this board has it", encoding="utf-8")
        daily = tmp_path / "dl-daily" / "pipeline-output-1"
        (daily / "data").mkdir(parents=True)
        (daily / "data" / "applications.md").write_text(tracker, encoding="utf-8")
        held = tmp_path / "export-artifact"          # what the export artifact holds
        (held / "reports").mkdir(parents=True)
        (held / "data").mkdir()
        (held / "data" / "applications.md").write_text("# the export's own tracker\n",
                                                       encoding="utf-8")
        calls = {"runs": [], "downloads": []}
        state = {"export_run": {"databaseId": 55, "createdAt": _days_ago(1)}, "fail": ""}

        def runs(workflows, *a, **k):
            calls["runs"].append(list(workflows))
            if workflows == state_sync.PIPELINE_WORKFLOWS:
                return {"databaseId": 1, "createdAt": _days_ago(0), "displayTitle": "Daily"}
            assert workflows == [state_sync.EXPORT_WORKFLOW]
            return state["export_run"]

        def download(run_id, dest, name_pattern="pipeline-output-*"):
            calls["downloads"].append(name_pattern)
            if name_pattern == "pipeline-output-*":
                return daily
            assert name_pattern == state_sync.EXPORT_ARTIFACT_PATTERN
            assert dest == state_sync.REPORT_EXPORT_CACHE
            if state["fail"]:
                raise state_sync.gh.GhError(state["fail"])
            # As gh does: nested a directory down, under the artifact's name.
            got = dest / f"reports-export-{run_id}"
            shutil.copytree(held, got, symlinks=True)
            return got

        monkeypatch.setattr(state_sync.gh, "latest_successful_run", runs)
        monkeypatch.setattr(state_sync.gh, "download_artifact", download)
        monkeypatch.setattr(state_sync.gh, "trigger_workflow",
                            lambda *a: pytest.fail("the backfill dispatched a workflow"))

        class Copy:
            career_ops = co
            reports = co / "reports"
            artifact = held
            daily_artifact = daily

            @staticmethod
            def trackers(text):
                """This tracker, on the board and in the daily's artifact."""
                for path in (co / "data" / "applications.md", daily / "data" / "applications.md"):
                    path.write_text(text, encoding="utf-8")

            @staticmethod
            def export(name, text):
                (held / "reports" / name).write_text(text, encoding="utf-8")

            @staticmethod
            def export_downloads():
                return calls["downloads"].count(state_sync.EXPORT_ARTIFACT_PATTERN)

        Copy.calls, Copy.state = calls, state
        return Copy

    def test_nothing_missing_asks_github_nothing_more(self, copy_):
        """The hourly Refresh must cost what it did: one run list, one download."""
        copy_.export("002-x.md", "Gamma")
        (copy_.reports / "002-x.md").write_text("Gamma", encoding="utf-8")
        # Found by its NUMBER, as the report pane finds it, under another name.
        (copy_.reports / "003-delta-ops-2026-12-01.md").write_text("Delta", encoding="utf-8")
        result = state_sync.refresh(copy_.career_ops)
        assert copy_.calls["runs"] == [state_sync.PIPELINE_WORKFLOWS]
        assert copy_.calls["downloads"] == ["pipeline-output-*"]
        assert result["backfilled"] == 0 and "missing_reports" not in result
        assert not state_sync.REPORT_EXPORT_FILE.exists()

    def test_a_row_with_no_report_link_is_not_missing(self, copy_):
        tracker = HEADER + ("| 1 | 2026-12-01 | Acme | Eng | 4.2/5 | Evaluated | ❌ "
                            "| [001](reports/001-x.md) | APPLY |\n"
                            "| 2 | 2026-12-01 | Gamma | New | N/A | SKIP | ❌ | — | dealbreaker |\n")
        copy_.trackers(tracker)
        state_sync.refresh(copy_.career_ops)
        assert copy_.calls["runs"] == [state_sync.PIPELINE_WORKFLOWS]

    def test_missing_with_no_export_run_downloads_nothing_and_counts(self, copy_):
        copy_.state["export_run"] = None
        result = state_sync.refresh(copy_.career_ops)
        assert copy_.calls["runs"] == [state_sync.PIPELINE_WORKFLOWS, [state_sync.EXPORT_WORKFLOW]]
        assert copy_.export_downloads() == 0
        assert (result["backfilled"], result["missing_reports"]) == (0, 2)
        assert "backfill_warning" not in result and not state_sync.REPORT_EXPORT_FILE.exists()

    def test_a_new_export_fills_in_only_the_missing_linked_reports(self, copy_):
        copy_.export("001-x.md", "Acme, as the export has it")
        copy_.export("002-x.md", "Gamma's report")
        copy_.export("003-x.md", "Delta's report")
        copy_.export("099-unlinked.md", "a report no row links")
        before = (copy_.reports / "001-x.md").read_bytes()
        result = state_sync.refresh(copy_.career_ops)
        assert (result["backfilled"], result.get("missing_reports")) == (2, None)
        assert (copy_.reports / "002-x.md").read_bytes() == (
            copy_.artifact / "reports" / "002-x.md").read_bytes()
        assert (copy_.reports / "003-x.md").read_text(encoding="utf-8") == "Delta's report"
        assert (copy_.reports / "001-x.md").read_bytes() == before        # never overwritten
        assert not (copy_.reports / "099-unlinked.md").exists()           # no row links it
        # The daily's tracker, just merged, is the one that stays.
        assert (copy_.career_ops / "data" / "applications.md").read_text(encoding="utf-8") == (
            _tracker(ACME, GAMMA, DELTA))
        assert json.loads(state_sync.REPORT_EXPORT_FILE.read_text(encoding="utf-8")) == {
            "run_id": 55}
        assert not state_sync.REPORT_EXPORT_CACHE.exists()     # the second copy is gone

    def test_the_same_export_is_not_downloaded_twice(self, copy_):
        copy_.export("002-x.md", "Gamma's report")                       # no Delta in it
        assert state_sync.refresh(copy_.career_ops)["backfilled"] == 1
        result = state_sync.refresh(copy_.career_ops)
        assert copy_.export_downloads() == 1
        assert (result["backfilled"], result["missing_reports"]) == (0, 1)
        # A newer export is.
        copy_.export("003-x.md", "Delta's report")
        copy_.state["export_run"] = {"databaseId": 56, "createdAt": _days_ago(0)}
        assert state_sync.refresh(copy_.career_ops)["backfilled"] == 1
        assert copy_.export_downloads() == 2

    def test_an_expired_export_is_not_downloaded(self, copy_):
        """Its artifact is gone: downloading it anyway would fail on every
        hourly Refresh, for good."""
        copy_.export("002-x.md", "Gamma's report")
        copy_.state["export_run"] = {
            "databaseId": 55, "createdAt": _days_ago(state_sync.EXPORT_RETENTION_DAYS + 1)}
        result = state_sync.refresh(copy_.career_ops)
        assert copy_.export_downloads() == 0
        assert (result["backfilled"], result["missing_reports"]) == (0, 2)

    def test_a_dead_link_finds_its_report_by_number(self, copy_):
        """A slug the model invented (#162) names a file that never existed;
        the board finds a report by its number, so the export's is the one."""
        tracker = _tracker(ACME, GAMMA, DELTA).replace("reports/002-x.md",
                                                       "reports/002-gamma-&-co.md")
        copy_.trackers(tracker)
        copy_.export("002-gamma-co-2026-12-01.md", "Gamma's report")
        assert state_sync.refresh(copy_.career_ops)["backfilled"] == 1
        assert data.find_report_file(copy_.reports, "002").name == "002-gamma-co-2026-12-01.md"

    @pytest.mark.parametrize("company, held", [
        ("NewCo", "002-oldco-2026-12-04.md"),        # a start-over: the old 002, older
        ("NewCo", "002-oldco-2026-12-08.md"),        # another company, the same day
        ("NewCo", "002-newco-2026-11-02.md"),        # the company, another evaluation
        ("Co", "002-oldco-2026-12-08.md"),           # a slug inside another's
    ])
    def test_a_dead_link_never_takes_another_roles_report(self, copy_, company, held):
        """A start-over that clears the cloud restarts its numbering at 001,
        and an Export Reports run from before it — still in its 7 days — holds
        the old reports under the very numbers the new rows carry. The one file
        with the row's number is someone else's evaluation; copied, it would be
        the row's report for good (its number on disk, never replaced), and
        feed its cover letter and tailored résumé too."""
        copy_.trackers(HEADER + (
            "| 1 | 2026-12-01 | Acme | Eng | 4.2/5 | Evaluated | ❌ | [001](reports/001-x.md) | A |\n"
            f"| 2 | 2026-12-08 | {company} | Ops | 4.2/5 | Evaluated | ❌ "
            f"| [002](reports/002-{company.lower()}-2026-12-08.md) | A |\n"))
        copy_.export(held, "another role's evaluation")
        result = state_sync.refresh(copy_.career_ops)
        assert (result["backfilled"], result["missing_reports"]) == (0, 1)
        assert data.find_report_file(copy_.reports, "002") is None
        # Skipped, not failed: the export is applied, and not fetched again.
        assert "backfill_warning" not in result
        assert json.loads(state_sync.REPORT_EXPORT_FILE.read_text(encoding="utf-8")) == {
            "run_id": 55}

    def test_a_report_is_only_copied_under_its_rows_number(self, copy_):
        """An older or hand-edited cloud row whose link names another number
        than its `[N]`. reconcile_trackers keeps local-only rows off each cloud
        row's `[N]` — 002 — not off whatever its link says, so Beta, this
        board's own, keeps 005; the export's 005-gamma.md copied in would be the
        report Beta's pane finds."""
        cloud = HEADER + (
            "| 1 | 2026-12-01 | Acme | Eng | 4.2/5 | Evaluated | ❌ | [001](reports/001-x.md) | A |\n"
            "| 2 | 2026-12-01 | Gamma | New | 4.2/5 | Evaluated | ❌ | [002](reports/005-gamma.md) | A |\n")
        beta = "| 3 | 2026-12-01 | Beta | Analyst | 4.2/5 | Evaluated | ❌ | [005](reports/005-beta.md) | A |\n"
        (copy_.daily_artifact / "data" / "applications.md").write_text(cloud, encoding="utf-8")
        (copy_.career_ops / "data" / "applications.md").write_text(cloud + beta, encoding="utf-8")
        (copy_.reports / "005-beta.md").write_text("Beta's own report", encoding="utf-8")
        copy_.export("005-gamma.md", "Gamma's report")
        result = state_sync.refresh(copy_.career_ops)
        merged = (copy_.career_ops / "data" / "applications.md").read_text(encoding="utf-8")
        assert "[005](reports/005-beta.md)" in merged          # the case: Beta kept 005
        assert (result["backfilled"], result["missing_reports"]) == (0, 1)
        assert sorted(p.name for p in copy_.reports.iterdir()) == ["001-x.md", "005-beta.md"]
        assert data.find_report_file(copy_.reports, "005").read_text(
            encoding="utf-8") == "Beta's own report"

    def test_odd_files_and_links_are_skipped(self, copy_):
        """Nothing but a plain report file, directly in the export's reports/,
        under a plain report name, for a plain `reports/<file>` link."""
        rows = (
            "| 1 | 2026-12-01 | Acme | Eng | 4.2/5 | Evaluated | ❌ | [001](reports/001-x.md) | A |\n"
            "| 4 | 2026-12-01 | Nested | A | 4.2/5 | Evaluated | ❌ | [004](reports/sub/004-n.md) | A |\n"
            "| 5 | 2026-12-01 | Script | B | 4.2/5 | Evaluated | ❌ | [005](reports/005-s.sh) | A |\n"
            "| 6 | 2026-12-01 | Folder | C | 4.2/5 | Evaluated | ❌ | [006](reports/006-d.md) | A |\n"
            "| 7 | 2026-12-01 | Lock | D | 4.2/5 | Evaluated | ❌ | [007](reports/007-RESERVED.md) | A |\n"
            "| 8 | 2026-12-01 | Up | E | 4.2/5 | Evaluated | ❌ | [008](reports/../data/008-u.md) | A |\n")
        tracker = HEADER + rows
        copy_.trackers(tracker)
        (copy_.artifact / "reports" / "sub").mkdir()
        copy_.export("sub/004-n.md", "nested")
        copy_.export("005-s.sh", "#!/bin/sh")
        (copy_.artifact / "reports" / "006-d.md").mkdir()
        copy_.export("007-RESERVED.md", '{"pid": 1}')
        (copy_.artifact / "data" / "008-u.md").write_text("beside the tracker", encoding="utf-8")
        result = state_sync.refresh(copy_.career_ops)
        assert result["backfilled"] == 0 and result["missing_reports"] == 5
        assert sorted(p.name for p in copy_.reports.iterdir()) == ["001-x.md"]
        assert sorted(p.name for p in (copy_.career_ops / "data").iterdir()) == [
            "applications.md"]
        # Skipped, not failed on: a copy attempted and failed (the folder, had
        # it got past the checks) leaves the export unrecorded, and every
        # Refresh would download the whole history again for its 7 days.
        assert "backfill_warning" not in result
        assert json.loads(state_sync.REPORT_EXPORT_FILE.read_text(encoding="utf-8")) == {
            "run_id": 55}

    def test_a_symlink_in_the_export_is_skipped(self, copy_, tmp_path):
        outside = tmp_path / "outside.md"
        outside.write_text("not a report", encoding="utf-8")
        try:
            (copy_.artifact / "reports" / "002-x.md").symlink_to(outside)
        except OSError:
            pytest.skip("this host cannot make a symlink")
        copy_.export("003-x.md", "Delta's report")
        result = state_sync.refresh(copy_.career_ops)
        assert (result["backfilled"], result["missing_reports"]) == (1, 1)
        assert not (copy_.reports / "002-x.md").exists()
        assert not (copy_.reports / "002-x.md").is_symlink()

    def test_a_reports_folder_that_is_a_link_is_skipped(self, copy_, tmp_path):
        """Each file is checked; a folder that is a link would carry them all
        somewhere else."""
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "002-x.md").write_text("from outside the export", encoding="utf-8")
        shutil.rmtree(copy_.artifact / "reports")
        try:
            (copy_.artifact / "reports").symlink_to(elsewhere, target_is_directory=True)
        except OSError:
            pytest.skip("this host cannot make a symlink")
        result = state_sync.refresh(copy_.career_ops)
        assert (result["backfilled"], result["missing_reports"]) == (0, 2)
        assert not (copy_.reports / "002-x.md").exists()

    def test_a_local_only_rows_report_is_never_filled(self, copy_):
        """Beta is this board's own (#4, an Add-Job) and its report was deleted
        here. The cloud has minted 004 since the daily this Refresh merges, and
        an export dispatched after that daily holds it: the cloud's report,
        not Beta's, under the very name Beta links."""
        local = _tracker(ACME, GAMMA, DELTA, (4, "Beta", "Analyst", "Evaluated"))
        (copy_.career_ops / "data" / "applications.md").write_text(local, encoding="utf-8")
        copy_.export("004-x.md", "another company's evaluation")
        copy_.export("002-x.md", "Gamma's report")
        result = state_sync.refresh(copy_.career_ops)
        assert result["backfilled"] == 1 and (copy_.reports / "002-x.md").exists()
        assert not (copy_.reports / "004-x.md").exists()
        assert "Beta" in (copy_.career_ops / "data" / "applications.md").read_text(encoding="utf-8")

    def test_a_failed_export_download_leaves_the_refresh_successful(self, copy_):
        copy_.export("002-x.md", "Gamma's report")
        copy_.state["fail"] = "no artifact matches any of the names or patterns provided"
        apps = copy_.career_ops / "data" / "applications.md"
        apps.write_text(_tracker(ACME), encoding="utf-8")                # behind the cloud
        result = state_sync.refresh(copy_.career_ops)
        assert result["run_id"] == 1 and "Gamma" in apps.read_text(encoding="utf-8")   # merged
        assert result["backfilled"] == 0 and result["missing_reports"] == 2
        assert "no artifact matches" in result["backfill_warning"]
        assert "warning" not in result                  # the page's red line stays the merge's
        assert not state_sync.REPORT_EXPORT_FILE.exists()             # so it is tried again
        copy_.state["fail"] = ""
        assert state_sync.refresh(copy_.career_ops)["backfilled"] == 1

    def test_any_other_failure_is_one_line_too(self, copy_, monkeypatch, capsys):
        def broken(*a, **k):
            raise RuntimeError("something unforeseen")
        monkeypatch.setattr(state_sync, "_apply_newest_export", broken)
        result = state_sync.refresh(copy_.career_ops)
        assert result["run_id"] == 1 and "something unforeseen" in result["backfill_warning"]
        assert "something unforeseen" in capsys.readouterr().out

    def test_a_copy_that_fails_is_tried_again(self, copy_, monkeypatch):
        copy_.export("002-x.md", "Gamma's report")
        copy_.export("003-x.md", "Delta's report")
        copy = state_sync._copy_new

        def full_disk(src, dest):
            if src.name == "003-x.md":
                raise OSError(28, "No space left on device")
            return copy(src, dest)
        monkeypatch.setattr(state_sync, "_copy_new", full_disk)
        result = state_sync.refresh(copy_.career_ops)
        assert (result["backfilled"], result["missing_reports"]) == (1, 1)
        assert "No space left" in result["backfill_warning"]
        assert not state_sync.REPORT_EXPORT_FILE.exists()
        monkeypatch.setattr(state_sync, "_copy_new", copy)
        assert state_sync.refresh(copy_.career_ops)["backfilled"] == 1

    def test_a_copy_cut_short_leaves_nothing_behind(self, copy_, monkeypatch):
        """The real _copy_new, its copy cut off part-way. A short file left
        behind would put the number on disk — so the row no longer counts as
        missing — and `create_new` would never replace it: the pane
        would show the cut-off report for good."""
        copy_.export("002-x.md", "Gamma's full report")
        dest, real = copy_.reports / "002-x.md", shutil.copyfileobj

        def cut(inp, out, *a, **k):
            if Path(out.name).name.startswith(f".{dest.name}."):
                out.write(inp.read(3))
                raise OSError(28, "No space left on device")
            return real(inp, out, *a, **k)
        monkeypatch.setattr(shutil, "copyfileobj", cut)
        result = state_sync.refresh(copy_.career_ops)
        assert result["backfilled"] == 0 and "No space left" in result["backfill_warning"]
        assert not dest.exists() and not list(dest.parent.glob(".*"))
        monkeypatch.setattr(shutil, "copyfileobj", real)
        assert state_sync.refresh(copy_.career_ops)["backfilled"] == 1
        assert dest.read_text(encoding="utf-8") == "Gamma's full report"

    def test_the_backfill_runs_under_the_sync_lock(self, copy_, monkeypatch):
        """It writes reports/, which the start-over reset deletes under the
        same lock."""
        held, real = [], state_sync.backfill_reports

        def spy(*a, **k):
            held.append(state_sync._sync_lock.locked() and state_sync.SYNC_LOCK_FILE.exists())
            return real(*a, **k)
        monkeypatch.setattr(state_sync, "backfill_reports", spy)
        copy_.export("002-x.md", "Gamma's report")
        assert state_sync.refresh(copy_.career_ops)["backfilled"] == 1
        assert held == [True]

    def test_an_artifact_with_no_tracker_backfills_the_last_pulled_ones(self, copy_):
        """Its merge is skipped, so the cloud's rows are the ones the last pull
        left (CLOUD_TRACKER_FILE)."""
        state_sync.CLOUD_TRACKER_FILE.parent.mkdir(parents=True, exist_ok=True)
        state_sync.CLOUD_TRACKER_FILE.write_text(_tracker(ACME, GAMMA, DELTA), encoding="utf-8")
        (copy_.daily_artifact / "data" / "applications.md").unlink()
        copy_.export("002-x.md", "Gamma's report")
        copy_.export("003-x.md", "Delta's report")
        assert state_sync.refresh(copy_.career_ops)["backfilled"] == 2

    def test_push_never_backfills(self, copy_, monkeypatch):
        """Push is for statuses: it pulls, and never waits on the history."""
        copy_.export("002-x.md", "Gamma's report")
        sent = []
        monkeypatch.setattr(state_sync.gh, "trigger_workflow", lambda *a: sent.append(a))
        data.record_status_override("1", "Applied")
        assert state_sync.push_pending(copy_.career_ops)["pushed"] == 1 and len(sent) == 1
        assert copy_.calls["runs"] == [state_sync.PIPELINE_WORKFLOWS]
        assert copy_.export_downloads() == 0 and not (copy_.reports / "002-x.md").exists()

    def test_copy_new_never_replaces_anything(self, tmp_path):
        src, dest = tmp_path / "src.md", tmp_path / "dest.md"
        src.write_text("new", encoding="utf-8")
        dest.write_text("old", encoding="utf-8")
        assert state_sync._copy_new(src, dest) is False
        assert dest.read_text(encoding="utf-8") == "old"


class TestCloudLinksReport:
    """The report pane's sentence for a report still in the cloud."""

    def test_a_number_the_pulled_cloud_tracker_links(self):
        state_sync.CLOUD_TRACKER_FILE.parent.mkdir(parents=True, exist_ok=True)
        state_sync.CLOUD_TRACKER_FILE.write_text(_tracker(ACME, GAMMA), encoding="utf-8")
        assert state_sync.cloud_links_report("002") and state_sync.cloud_links_report("2")
        assert not state_sync.cloud_links_report("003")
        assert not state_sync.cloud_links_report("x")

    def test_no_pulled_tracker_keeps_the_local_ui_as_it_was(self):
        assert not state_sync.cloud_links_report("001")


class TestExportWorkflowMirror:
    """The workflow name, artifact pattern and retention backfill_reports
    restates, held to export-reports.yml."""

    @pytest.fixture
    def upload(self):
        yaml = pytest.importorskip("yaml")
        doc = yaml.safe_load((ROOT / ".github" / "workflows" / state_sync.EXPORT_WORKFLOW)
                             .read_text(encoding="utf-8"))
        steps = [s for job in doc["jobs"].values() for s in job.get("steps", [])
                 if str(s.get("uses", "")).startswith("actions/upload-artifact")]
        assert len(steps) == 1
        return steps[0]["with"]

    def test_the_pattern_matches_the_artifact_it_uploads(self, upload):
        import fnmatch
        name = str(upload["name"]).replace("${{ github.run_id }}", "123456")
        assert "${{" not in name and fnmatch.fnmatch(name, state_sync.EXPORT_ARTIFACT_PATTERN)
        # ...and not the daily's, which a pattern too wide would also download.
        assert not fnmatch.fnmatch("pipeline-output-123456", state_sync.EXPORT_ARTIFACT_PATTERN)

    def test_the_retention_is_the_uploads(self, upload):
        assert int(upload["retention-days"]) == state_sync.EXPORT_RETENTION_DAYS


# ── The pipeline-state group: ▶ Run now, and Push's dispatch ────────────────

# Every status a run can have that is not `completed` (GitHub's list for the
# runs endpoint's `status` filter, less the conclusions), and null.
NOT_COMPLETED = ["queued", "requested", "waiting", "pending", "in_progress",
                 "action_required", None]


def _gh_run(workflow, status, *, conclusion=None, created="2026-12-08T12:00:00Z",
            started=None, updated=None, path=None, url="https://github.com/pat/js/actions/runs/1",
            run_id=1):
    """One run as gh.recent_runs answers it: `workflow` read off `path` by
    gh's own rule, so a test cannot hand state_sync a shape it never gets."""
    path = f".github/workflows/{workflow}" if path is None else path
    return {"id": run_id, "path": path, "status": status, "conclusion": conclusion,
            "event": "workflow_dispatch", "created_at": created, "run_started_at": started,
            "updated_at": updated or created, "html_url": url,
            "workflow": state_sync.gh.workflow_of(path)}


@pytest.fixture
def runs(monkeypatch):
    """What GitHub lists: set `listed[:]`, or put a GhError in it to fail."""
    listed: list = []

    def recent_runs(*a, **k):
        if listed and isinstance(listed[0], Exception):
            raise listed[0]
        return list(listed)
    monkeypatch.setattr(state_sync.gh, "recent_runs", recent_runs)
    return listed


@pytest.fixture
def dispatched(monkeypatch):
    sent = []
    monkeypatch.setattr(state_sync.gh, "trigger_workflow", lambda *a: sent.append(a))
    return sent


class TestGroupActivity:
    @pytest.mark.parametrize("workflow", state_sync.STATE_GROUP_WORKFLOWS)
    @pytest.mark.parametrize("status", NOT_COMPLETED)
    def test_every_group_run_not_completed_is_busy(self, runs, workflow, status):
        runs[:] = [_gh_run(workflow, status)]
        assert state_sync.group_activity()["busy"] == runs

    def test_finished_runs_and_runs_outside_the_group_are_not(self, runs):
        """export-reports.yml restores and never saves, so it is outside the
        group on purpose; a test run is nothing to do with the cache."""
        runs[:] = [_gh_run("daily-pipeline.yml", "completed", conclusion="success"),
                   _gh_run(state_sync.EXPORT_WORKFLOW, "in_progress"),
                   _gh_run("tests.yml", "queued")]
        assert state_sync.group_activity()["busy"] == []

    def test_a_run_with_no_workflow_is_counted_busy(self, runs):
        """Fail closed: a run whose `path` is missing could be the group's,
        and reading it as not would reopen the eviction the check exists for."""
        runs[:] = [{**_gh_run("daily-pipeline.yml", "queued"), "path": None, "workflow": ""}]
        assert len(state_sync.group_activity()["busy"]) == 1
        runs[:] = [{**runs[0], "status": "completed"}]
        assert state_sync.group_activity()["busy"] == []

    def test_the_ref_spelling_is_the_same_workflow(self, runs):
        runs[:] = [_gh_run("", "in_progress",
                           path=".github/workflows/edit-tracker.yml@refs/heads/main")]
        assert state_sync.group_activity()["busy"][0]["workflow"] == state_sync.EDIT_WORKFLOW

    def test_the_last_daily_is_the_newest_finished_one_with_its_minutes(self, runs):
        runs[:] = [_gh_run("daily-pipeline.yml", "in_progress", created="2026-12-08T12:00:00Z"),
                   _gh_run("daily-pipeline.yml", "completed", conclusion="failure",
                           created="2026-12-07T12:00:00Z", started="2026-12-07T12:01:00Z",
                           updated="2026-12-07T12:43:30Z"),
                   _gh_run("daily-pipeline.yml", "completed", conclusion="success",
                           created="2026-12-06T12:00:00Z", updated="2026-12-06T13:00:00Z")]
        last = state_sync.group_activity()["last_daily"]
        assert last["created_at"] == "2026-12-07T12:00:00Z" and last["conclusion"] == "failure"
        assert last["minutes"] == 43          # 42.5 from its start, rounded up as billed

    @pytest.mark.parametrize("run, minutes", [
        ({"created_at": "2026-12-08T12:00:00Z", "updated_at": "2026-12-08T12:10:00Z"}, 10),
        ({"created_at": "2026-12-08T12:00:00Z", "run_started_at": "2026-12-08T12:05:00Z",
          "updated_at": "2026-12-08T12:05:10Z"}, 1),
        ({"created_at": "nonsense", "updated_at": "2026-12-08T12:10:00Z"}, None),
        ({"created_at": "2026-12-08T12:10:00Z", "updated_at": "2026-12-08T12:00:00Z"}, None),
    ])
    def test_run_minutes(self, run, minutes):
        assert state_sync.run_minutes(run) == minutes


class TestRunDaily:
    """▶ Run now dispatches the daily unless a run of the pipeline-state group
    is in its way: GitHub keeps one pending run per group and cancels it for
    the next, so a Run then would cancel a queued Push's Edit Tracker (whose
    changes Push has already cleared) or a queued daily."""

    def test_nothing_in_the_way_starts_the_daily(self, runs, dispatched):
        runs[:] = [_gh_run("daily-pipeline.yml", "completed", conclusion="success"),
                   _gh_run(state_sync.EXPORT_WORKFLOW, "in_progress")]
        assert state_sync.run_daily() == {"workflow": state_sync.DAILY_WORKFLOW}
        assert dispatched == [(state_sync.DAILY_WORKFLOW,)]

    @pytest.mark.parametrize("workflow, said", [
        ("daily-pipeline.yml", "A search is already running on GitHub — its new roles arrive "
                               "here after the next Refresh."),
        ("edit-tracker.yml", "Your status changes are being saved to GitHub right now — try "
                             "again in a minute or two."),
        ("seed-reports.yml", "A maintenance job is running on your GitHub copy — try again "
                             "later."),
    ])
    @pytest.mark.parametrize("status", NOT_COMPLETED)
    def test_a_group_run_not_finished_refuses_it(self, runs, dispatched, workflow, said, status):
        runs[:] = [_gh_run(workflow, status, created="2026-12-08T11:00:00Z",
                           url="https://github.com/pat/js/actions/runs/9")]
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.run_daily()
        assert e.value.status == 409 and e.value.detail == said
        assert e.value.busy == [{"workflow": workflow, "status": status or "",
                                 "created_at": "2026-12-08T11:00:00Z",
                                 "url": "https://github.com/pat/js/actions/runs/9"}]
        assert dispatched == []

    def test_the_search_is_named_first(self, runs, dispatched):
        """And comes first in `busy`, whose first entry is the time the page
        shows beside the sentence: GitHub lists newest first, which put a
        Push's Edit Tracker waiting behind the running search ahead of it."""
        runs[:] = [_gh_run("edit-tracker.yml", "pending", created="2026-12-08T13:40:00Z"),
                   _gh_run("daily-pipeline.yml", "in_progress", created="2026-12-08T12:00:00Z")]
        for refused in (lambda: state_sync.run_daily(), lambda: state_sync.run_status()):
            try:
                said = refused()
            except state_sync.SyncError as e:
                said = {"detail": e.detail, "busy": e.busy}
            assert said["detail"].startswith("A search is already running")
            assert [(b["workflow"], b["created_at"]) for b in said["busy"]] == [
                (state_sync.DAILY_WORKFLOW, "2026-12-08T12:00:00Z"),
                (state_sync.EDIT_WORKFLOW, "2026-12-08T13:40:00Z")]

    def test_of_two_searches_the_running_one_is_named(self, runs, dispatched):
        """The sentence says a search is running, so the time beside it is the
        running one's, not that of the scheduled one queued behind it."""
        runs[:] = [_gh_run("daily-pipeline.yml", "pending", created="2026-12-08T12:00:00Z"),
                   _gh_run("daily-pipeline.yml", "in_progress", created="2026-12-08T11:30:00Z")]
        busy = state_sync.run_status()["busy"]
        assert [(b["status"], b["created_at"]) for b in busy] == [
            ("in_progress", "2026-12-08T11:30:00Z"), ("pending", "2026-12-08T12:00:00Z")]

    def test_a_run_github_cannot_say_the_workflow_of_refuses_it(self, runs, dispatched):
        runs[:] = [{**_gh_run("daily-pipeline.yml", "queued"), "path": None, "workflow": ""}]
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.run_daily()
        assert e.value.status == 409 and "Something is already running" in e.value.detail
        assert dispatched == []

    def test_runs_it_cannot_list_start_nothing(self, runs, dispatched):
        """Blind, a dispatch could cancel a queued Push: fail closed."""
        runs[:] = [state_sync.gh.GhError("HTTP 502: Bad Gateway")]
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.run_daily()
        assert e.value.status == 502 and "HTTP 502" in e.value.detail
        assert isinstance(e.value.__cause__, state_sync.gh.GhError)
        assert dispatched == []

    def test_a_second_press_before_github_lists_the_first_is_refused(self, runs, dispatched,
                                                                     monkeypatch):
        """GitHub lists a dispatched run only seconds later, so the listing
        alone would let a second press start a second search."""
        clock = [1000.0]
        monkeypatch.setattr(state_sync.time, "monotonic", lambda: clock[0])
        state_sync.run_daily()
        clock[0] += state_sync.RUN_SETTLE_SECONDS - 1
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.run_daily()
        assert e.value.status == 409 and e.value.detail.startswith("A search is already running")
        (busy,) = e.value.busy
        assert busy["workflow"] == state_sync.DAILY_WORKFLOW and busy["status"] == "requested"
        assert busy["created_at"].endswith("Z") and busy["url"] == ""
        clock[0] += 2
        state_sync.run_daily()
        assert dispatched == [(state_sync.DAILY_WORKFLOW,)] * 2

    def test_a_dispatch_gh_refused_is_not_remembered(self, runs, monkeypatch):
        def refused(*a):
            raise state_sync.gh.GhError("HTTP 403: Resource not accessible by integration")
        monkeypatch.setattr(state_sync.gh, "trigger_workflow", refused)
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.run_daily()
        assert e.value.status == 502 and "HTTP 403" in e.value.detail
        assert state_sync._dispatches == {}

    def test_once_github_lists_the_dispatch_the_listing_decides(self, runs, dispatched,
                                                                monkeypatch):
        """Run ids only grow, so a run of the workflow newer than every run
        listed before the dispatch is that dispatch (or one after it): from
        then on what GitHub says about it is what counts."""
        clock = [1000.0]
        monkeypatch.setattr(state_sync.time, "monotonic", lambda: clock[0])
        runs[:] = [_gh_run("daily-pipeline.yml", "completed", conclusion="success", run_id=7)]
        state_sync.run_daily()
        clock[0] += 5
        runs[:] = [_gh_run("daily-pipeline.yml", "in_progress", run_id=8,
                           created="2026-12-08T12:00:05Z"), *runs]
        busy = state_sync.run_status()["busy"]
        assert [(b["status"], b["created_at"]) for b in busy] == [
            ("in_progress", "2026-12-08T12:00:05Z")]

    def test_a_push_github_does_not_list_yet_refuses_it(self, career_ops, offline, pulled,
                                                        runs, monkeypatch):
        """A Push's Edit Tracker is running (or about to) before GitHub lists
        it, and a search dispatched then would wait behind it — where the
        next Push would cancel it. Once GitHub lists the Edit Tracker as
        finished, nothing is in the way."""
        clock = [1000.0]
        monkeypatch.setattr(state_sync.time, "monotonic", lambda: clock[0])
        data.record_status_override("1", "Applied")
        state_sync.push_pending(career_ops)
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.run_daily()
        assert e.value.detail.startswith("Your status changes are being saved")
        assert [(b["workflow"], b["status"]) for b in e.value.busy] == [
            (state_sync.EDIT_WORKFLOW, "requested")]
        runs[:] = [_gh_run("edit-tracker.yml", "completed", conclusion="success", run_id=2)]
        assert state_sync.run_daily() == {"workflow": state_sync.DAILY_WORKFLOW}

    def test_one_start_at_a_time(self, runs, dispatched, monkeypatch):
        listed = []
        monkeypatch.setattr(state_sync.gh, "recent_runs", lambda *a, **k: listed.append(1) or [])
        assert state_sync._run_lock.acquire(blocking=False)
        try:
            with pytest.raises(state_sync.SyncError) as e:
                state_sync.run_daily()
        finally:
            state_sync._run_lock.release()
        assert e.value.status == 409 and e.value.detail == state_sync.RUN_STARTING
        assert listed == [] and dispatched == []

    def test_the_status_says_what_the_last_run_took(self, runs):
        runs[:] = [_gh_run("daily-pipeline.yml", "completed", conclusion="success",
                           created="2026-12-07T12:00:00Z", started="2026-12-07T12:00:30Z",
                           updated="2026-12-07T12:20:00Z", url="u")]
        assert state_sync.run_status() == {
            "busy": [], "detail": "",
            "last": {"created_at": "2026-12-07T12:00:00Z", "started_at": "2026-12-07T12:00:30Z",
                     "updated_at": "2026-12-07T12:20:00Z", "conclusion": "success",
                     "minutes": 20, "url": "u"}}
        runs[:] = []
        assert state_sync.run_status() == {"busy": [], "detail": "", "last": None}


class TestPushWaitsForAQueuedRun:
    """Push refuses while a run of the group is `pending`: its Edit Tracker
    would cancel that run, or a Push before it whose changes are already
    cleared here. A run in progress is no reason — the dispatch queues behind
    it — and a listing that fails is not either: Push working matters more."""

    @pytest.mark.parametrize("workflow, what", [("daily-pipeline.yml", "A search"),
                                                ("edit-tracker.yml", "Your last Push"),
                                                ("seed-reports.yml", "A maintenance job")])
    def test_a_pending_run_refuses_it_and_the_changes_stay(self, career_ops, offline, pulled,
                                                           runs, workflow, what):
        runs[:] = [_gh_run(workflow, "pending")]
        data.record_status_override("1", "Applied")
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.push_pending(career_ops)
        assert e.value.status == 409
        assert e.value.detail == state_sync.PUSH_WOULD_CANCEL.format(what=what)
        assert offline == []
        assert data.load_status_overrides() == {"1": "Applied"}
        assert state_sync.load_pushed_overrides() == {}

    @pytest.mark.parametrize("status", ["in_progress", "queued", "completed"])
    def test_a_run_that_is_not_waiting_on_the_group_does_not(self, career_ops, offline, pulled,
                                                             runs, status):
        """But a Push sent behind a run that is going waits on GitHub as the
        group's pending run, where a dispatch from outside the board — the
        schedule, the Actions tab — would cancel it, possibly hours later:
        the answer says so."""
        runs[:] = [_gh_run("daily-pipeline.yml", status)]
        data.record_status_override("1", "Applied")
        result = state_sync.push_pending(career_ops)
        assert result["pushed"] == 1
        assert [w for w, _ in offline] == [state_sync.EDIT_WORKFLOW]
        if status == "completed":
            assert "queued_behind" not in result
        else:
            assert result["queued_behind"] == state_sync.QUEUED_BEHIND.format(
                what="the search running there now")
            assert "Actions tab" in result["queued_behind"]

    def test_a_second_push_before_github_lists_the_first_is_refused(
            self, career_ops, offline, pulled, runs, monkeypatch):
        """With a search going, the first Push's Edit Tracker waits behind it
        before GitHub lists it, and a second Push then would cancel it — its
        changes already cleared here. Listed as pending, the listing says so
        itself; past RUN_SETTLE_SECONDS the record is no longer believed."""
        clock = [1000.0]
        monkeypatch.setattr(state_sync.time, "monotonic", lambda: clock[0])
        runs[:] = [_gh_run("daily-pipeline.yml", "in_progress", run_id=5)]
        data.record_status_override("1", "Applied")
        assert state_sync.push_pending(career_ops)["pushed"] == 1
        data.record_status_override("1", "Rejected")
        clock[0] += 5
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.push_pending(career_ops)
        assert e.value.status == 409
        assert e.value.detail == state_sync.PUSH_WOULD_CANCEL.format(what="Your last Push")
        assert len(offline) == 1
        assert [data.override_status(v) for v in data.load_status_overrides().values()] == [
            "Rejected"]
        clock[0] += state_sync.RUN_SETTLE_SECONDS
        assert state_sync.push_pending(career_ops)["pushed"] == 1

    def test_a_push_behind_a_push_that_is_running_goes_ahead(self, career_ops, offline, pulled,
                                                             runs, monkeypatch):
        """Nothing else going: the first Push's Edit Tracker runs at once, and
        the second waits behind it, cancelling nothing."""
        monkeypatch.setattr(state_sync.time, "monotonic", lambda: 1000.0)
        data.record_status_override("1", "Applied")
        assert "queued_behind" not in state_sync.push_pending(career_ops)
        data.record_status_override("1", "Rejected")
        result = state_sync.push_pending(career_ops)
        assert result["pushed"] == 1 and len(offline) == 2
        assert result["queued_behind"] == state_sync.QUEUED_BEHIND.format(
            what="the save from your last Push")

    def test_a_push_behind_two_unlisted_dispatches_is_refused(self, career_ops, offline, pulled,
                                                              runs, monkeypatch):
        """A Run's search started first and the Push's Edit Tracker waits
        behind it, neither listed yet: one run of the group runs at a time,
        so of the two the newer is the one waiting, and a Push would cancel
        it."""
        monkeypatch.setattr(state_sync.time, "monotonic", lambda: 1000.0)
        state_sync.run_daily()
        data.record_status_override("1", "Applied")
        first = state_sync.push_pending(career_ops)
        assert first["queued_behind"] == state_sync.QUEUED_BEHIND.format(
            what="the search running there now")
        data.record_status_override("1", "Rejected")
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.push_pending(career_ops)
        assert e.value.detail == state_sync.PUSH_WOULD_CANCEL.format(what="Your last Push")

    def test_runs_it_cannot_list_do_not_stop_it(self, career_ops, offline, pulled, runs, capsys):
        runs[:] = [state_sync.gh.GhError("HTTP 502: Bad Gateway")]
        data.record_status_override("1", "Applied")
        result = state_sync.push_pending(career_ops)
        assert result["pushed"] == 1 and "queued_behind" not in result
        assert "couldn't list this copy's runs" in capsys.readouterr().out

    def test_a_push_sent_blind_still_holds_off_the_next(self, career_ops, offline, pulled,
                                                        runs, monkeypatch):
        """A Push whose listing failed knows no newest run id to wait past, so
        no run GitHub lists afterwards is its own. Read as 0, any older
        finished Edit Tracker looked like it, and a second Push seconds later
        cancelled the first's, waiting behind a search with its changes
        already cleared here. It counts as in flight for the whole window."""
        clock = [1000.0]
        monkeypatch.setattr(state_sync.time, "monotonic", lambda: clock[0])
        runs[:] = [state_sync.gh.GhError("HTTP 502: Bad Gateway")]
        data.record_status_override("1", "Applied")
        assert state_sync.push_pending(career_ops)["pushed"] == 1
        runs[:] = [_gh_run("daily-pipeline.yml", "in_progress", run_id=1002),
                   _gh_run("edit-tracker.yml", "completed", conclusion="success", run_id=1001)]
        data.record_status_override("1", "Rejected")
        clock[0] += 1
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.push_pending(career_ops)
        assert e.value.status == 409
        assert e.value.detail == state_sync.PUSH_WOULD_CANCEL.format(what="Your last Push")
        assert len(offline) == 1
        assert [data.override_status(v) for v in data.load_status_overrides().values()] == [
            "Rejected"]
        clock[0] += state_sync.RUN_SETTLE_SECONDS
        assert state_sync.push_pending(career_ops)["pushed"] == 1

    def test_the_refusal_says_what_it_waits_for_not_a_time(self):
        """A waiting run starts only when the one ahead finishes — a search
        can take two hours — so "in a few minutes" would be refused again."""
        said = state_sync.PUSH_WOULD_CANCEL.format(what="Your last Push")
        assert "minutes" not in said and "once it has started" in said

    def test_nothing_to_dispatch_asks_nothing(self, career_ops, offline, pulled, monkeypatch):
        """Only a dispatch can cancel a run, so a Push that sends nothing to
        the cloud (every change for a row only this board has) never asks."""
        (career_ops / "data" / "applications.md").write_text(
            _tracker(ACME, (2, "Beta", "Analyst", "Evaluated")), encoding="utf-8")
        monkeypatch.setattr(state_sync.gh, "recent_runs",
                            lambda *a, **k: pytest.fail("listed runs with nothing to send"))
        rows = data.parse_applications(career_ops / "data" / "applications.md", commutable=())
        data.record_row_status(rows, rows[1], "Applied")
        assert state_sync.push_pending(career_ops)["saved_locally"] == 1

    def test_what_was_saved_on_the_board_is_saved_and_said(self, career_ops, offline, runs):
        """The local saves come before the dispatch, so a refusal after them
        says they were made; the cloud's change stays pending."""
        (career_ops / "data" / "applications.md").write_text(
            _tracker(ACME, (2, "Beta", "Analyst", "Evaluated")), encoding="utf-8")
        state_sync.CLOUD_TRACKER_FILE.parent.mkdir(parents=True, exist_ok=True)
        state_sync.CLOUD_TRACKER_FILE.write_text(_tracker(ACME), encoding="utf-8")
        runs[:] = [_gh_run("edit-tracker.yml", "pending")]
        apps = career_ops / "data" / "applications.md"
        rows = data.parse_applications(apps, commutable=())
        data.record_row_status(rows, rows[0], "Applied")
        data.record_row_status(rows, rows[1], "Rejected")
        with pytest.raises(state_sync.SyncError) as e:
            state_sync.push_pending(career_ops)
        assert e.value.detail.endswith("(1 change to roles the cloud doesn't have yet was "
                                       "saved on this board.)")
        assert offline == []
        statuses = {r["company"]: r["status_canonical"]
                    for r in data.parse_applications(apps, commutable=())}
        assert statuses == {"Acme": "Evaluated", "Beta": "Rejected"}
        assert [data.override_status(v) for v in data.load_status_overrides().values()] == [
            "Applied"]


class TestARefreshThatSends:
    """`refresh(send=True)`, for a board refreshed on a timer: what is waiting
    goes with it, and nothing about that can fail the Refresh (#194)."""

    @pytest.fixture
    def cloud(self, tmp_path, monkeypatch, career_ops):
        """The daily's artifact, the same rows as here; returns the dispatches."""
        art = tmp_path / "dl" / "pipeline-output-1"
        (art / "data").mkdir(parents=True)
        (art / "data" / "applications.md").write_text(TRACKER, encoding="utf-8")
        pulls, sent = [], []
        monkeypatch.setattr(state_sync.gh, "latest_successful_run", daily_only({"databaseId": 1}))
        monkeypatch.setattr(state_sync.gh, "download_artifact", lambda *a: pulls.append(a) or art)
        monkeypatch.setattr(state_sync.gh, "trigger_workflow", lambda *a: sent.append(a))
        self.pulls = pulls
        return sent

    @staticmethod
    def waiting():
        return {num: data.override_status(v) for num, v in data.load_status_overrides().items()}

    def test_what_is_waiting_goes_with_it(self, career_ops, cloud, runs):
        data.record_status_override("1", "Applied")
        said = state_sync.refresh(career_ops, send=True)
        assert said["rows"] and said["push"]["pushed"] == 1 and "push_waits" not in said
        ((workflow, fields),) = cloud
        assert workflow == state_sync.EDIT_WORKFLOW
        assert nameless(json.loads(fields["status_overrides_json"])) == {"1": "Applied"}
        assert data.load_status_overrides() == {}
        assert state_sync.load_pushed_overrides() == {"1": "Applied"}
        assert len(self.pulls) == 1                       # the Refresh's own, not a second
        assert "push" not in state_sync.refresh(career_ops, send=True) and len(cloud) == 1

    def test_nothing_goes_unless_asked(self, career_ops, cloud, runs):
        data.record_status_override("1", "Applied")
        assert not {"push", "push_waits"} & set(state_sync.refresh(career_ops))
        assert cloud == [] and self.waiting() == {"1": "Applied"}

    @pytest.mark.parametrize("status", ["in_progress", "queued", "pending"])
    def test_never_behind_a_run_that_is_going(self, career_ops, cloud, runs, status):
        """A Push by hand may wait there and says what could cancel it; nobody
        would read that here."""
        runs[:] = [_gh_run("daily-pipeline.yml", status)]
        data.record_status_override("1", "Applied")
        said = state_sync.refresh(career_ops, send=True)
        assert said["push_waits"] == state_sync.PUSH_NEXT_TIME and "push" not in said
        assert cloud == [] and self.waiting() == {"1": "Applied"}
        runs[:] = []
        assert state_sync.refresh(career_ops, send=True)["push"]["pushed"] == 1

    def test_nor_when_the_runs_cannot_be_listed(self, career_ops, cloud, monkeypatch):
        def fail(*a, **k):
            raise state_sync.gh.GhError("HTTP 502")
        monkeypatch.setattr(state_sync.gh, "recent_runs", fail)
        data.record_status_override("1", "Applied")
        assert state_sync.refresh(career_ops, send=True)["push_waits"] == state_sync.PUSH_NEXT_TIME
        assert cloud == [] and self.waiting() == {"1": "Applied"}

    @pytest.mark.parametrize("error", [state_sync.gh.GhError("HTTP 403"), OSError(28, "No space left")])
    def test_a_send_that_fails_leaves_the_refresh_standing(self, career_ops, cloud, runs, monkeypatch, error):
        def fail(*a):
            raise error
        monkeypatch.setattr(state_sync.gh, "trigger_workflow", fail)
        data.record_status_override("1", "Applied")
        said = state_sync.refresh(career_ops, send=True)
        assert said["rows"] and str(error) in said["push_waits"]
        assert self.waiting() == {"1": "Applied"}
