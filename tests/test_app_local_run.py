"""Tests for the local pipeline run endpoints (pipeline/app/local_run.py +
server routes). The orchestrate subprocess is faked — these cover option→flag
mapping, single-flight, stage parsing from the log, and cancel."""

import importlib

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from pipeline.app import local_run  # noqa: E402


class FakeProc:
    # A dead-but-fixed pid: start() writes proc.pid to the pid file, but every
    # test keeps a live Popen in _state, so the orphan (pid-file) path is never
    # the running signal here — the value just has to exist.
    def __init__(self, cmd):
        self.cmd = cmd
        self.pid = 424242
        self._exit = None
        self.terminated = False

    def poll(self):
        return self._exit

    def terminate(self):
        self.terminated = True
        self._exit = 1

    def wait(self, timeout=None):
        return self._exit

    def kill(self):
        self._exit = 9

    def finish(self, code=0):
        self._exit = code


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CAREER_OPS_PATH", str(tmp_path / "career-ops"))
    (tmp_path / "career-ops" / "data").mkdir(parents=True)
    (tmp_path / "career-ops" / "data" / "applications.md").write_text(
        "# Applications Tracker\n\n| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n",
        encoding="utf-8",
    )
    from pipeline.app import server
    importlib.reload(server)
    return TestClient(server.app, base_url="http://localhost")


@pytest.fixture
def fake_popen(tmp_path, monkeypatch):
    """Replace Popen with a fake and isolate module state + log path."""
    spawned = []

    def popen(cmd, **kwargs):
        proc = FakeProc(cmd)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(local_run.subprocess, "Popen", popen)
    monkeypatch.setattr(local_run, "LOG_PATH", tmp_path / "local-run.log")
    monkeypatch.setattr(local_run, "PID_PATH", tmp_path / "local-run.pid")
    local_run._state.clear()
    yield spawned
    local_run._state.clear()


@pytest.fixture
def isolate_local_run(tmp_path, monkeypatch):
    """Redirect the log + pid paths and reset module state WITHOUT patching
    subprocess.Popen — so the orphan tests can spawn a real, genuinely-live
    child to act as the lock holder (fake_popen would replace Popen globally and
    hand back a dead FakeProc)."""
    monkeypatch.setattr(local_run, "LOG_PATH", tmp_path / "local-run.log")
    monkeypatch.setattr(local_run, "PID_PATH", tmp_path / "local-run.pid")
    local_run._state.clear()
    yield
    local_run._state.clear()


class TestChildEnv:
    """The child (orchestrate.py) runs its own load_dotenv(override=False), so
    _child_env strips the server's STARTUP .env values and lets the child reload
    the CURRENT .env — picking up edits, honoring removals, and preserving
    shell-export precedence."""

    def test_strips_dotenv_origin_value_so_child_reloads(self, monkeypatch):
        # A value still equal to the startup snapshot came from .env (not a shell
        # export) → stripped, so the child's own load_dotenv re-reads current .env.
        monkeypatch.setenv("BATCH_MODEL", "startup-model")
        env = local_run._child_env(snapshot={"BATCH_MODEL": "startup-model"})
        assert "BATCH_MODEL" not in env
        assert env["PYTHONUNBUFFERED"] == "1"

    def test_preserves_shell_override(self, monkeypatch):
        # Inherited value differs from the snapshot → it's a shell export, which
        # must keep beating .env (matching load_dotenv(override=False)).
        monkeypatch.setenv("BATCH_MODEL", "shell-value")
        env = local_run._child_env(snapshot={"BATCH_MODEL": "dotenv-value"})
        assert env["BATCH_MODEL"] == "shell-value"

    def test_removed_key_is_stripped(self, monkeypatch):
        # Key was .env-origin at startup, still inherited, now removed from .env:
        # stripping unsets it in the child (an overlay never could).
        monkeypatch.setenv("OLD_KEY", "v")
        env = local_run._child_env(snapshot={"OLD_KEY": "v"})
        assert "OLD_KEY" not in env

    def test_missing_snapshot_keeps_environment(self):
        env = local_run._child_env(snapshot={})
        assert env["PYTHONUNBUFFERED"] == "1"


class TestBuildCmd:
    def test_defaults(self):
        cmd = local_run._build_cmd({})
        assert cmd[1].endswith("orchestrate.py")
        assert "--evaluate-batch" in cmd
        assert "--easy-apply-only" not in cmd and "--no-easy-apply" not in cmd

    def test_pass_selection(self):
        assert "--easy-apply-only" in local_run._build_cmd({"passes": "easy-only"})
        assert "--no-easy-apply" in local_run._build_cmd({"passes": "no-easy"})

    def test_evaluate_off(self):
        assert "--evaluate-batch" not in local_run._build_cmd({"evaluate": False})


class TestRunLocalEndpoints:
    def test_start_returns_running_status(self, client, fake_popen):
        r = client.post("/api/run-local", json={"passes": "easy-only", "evaluate": True})
        assert r.status_code == 200
        body = r.json()
        assert body["started"] is True and body["running"] is True
        assert body["ok"] is None   # run outcome unknown while running
        assert "--easy-apply-only" in fake_popen[0].cmd

    def test_single_flight_409(self, client, fake_popen):
        assert client.post("/api/run-local", json={}).status_code == 200
        r = client.post("/api/run-local", json={})
        assert r.status_code == 409

    def test_invalid_passes_400(self, client, fake_popen):
        assert client.post("/api/run-local", json={"passes": "everything"}).status_code == 400

    def test_status_parses_stages_from_log(self, client, fake_popen, tmp_path):
        client.post("/api/run-local", json={})
        (tmp_path / "local-run.log").write_text(
            "[scrape] pass 1: 40 results\n[filter] 12 kept\n[screen] checking...\n",
            encoding="utf-8",
        )
        s = client.get("/api/run-local/status").json()
        assert s["running"] is True
        assert s["stage"] == "screen"
        assert s["stages_seen"] == ["scrape", "filter", "screen"]
        assert "[filter] 12 kept" in s["log_tail"]

    def test_completion_reports_exit_code(self, client, fake_popen, tmp_path):
        client.post("/api/run-local", json={})
        fake_popen[0].finish(0)
        s = client.get("/api/run-local/status").json()
        assert s["running"] is False and s["exit_code"] == 0 and s["ok"] is True
        # a new run can start after completion
        assert client.post("/api/run-local", json={}).status_code == 200

    def test_failure_reports_exit_code(self, client, fake_popen):
        client.post("/api/run-local", json={})
        fake_popen[0].finish(3)
        s = client.get("/api/run-local/status").json()
        assert s["exit_code"] == 3 and s["ok"] is False

    def test_an_unclean_merge_is_told_from_a_crash(self, client, fake_popen, tmp_path):
        # orchestrate exits 1 for both; only its last line tells them apart,
        # and only the unclean merge finished every stage.
        from pipeline._batch_common import MERGE_NOT_CLEAN_LINE
        log = tmp_path / "local-run.log"
        client.post("/api/run-local", json={})
        log.write_text("[batch-eval] done — processed=2 failed=0\n"
                       f"{MERGE_NOT_CLEAN_LINE} — see the [batch] lines above; exiting 1\n",
                       encoding="utf-8")
        fake_popen[0].finish(1)
        s = client.get("/api/run-local/status").json()
        assert s["ok"] is False and s["merge_not_clean"] is True

        client.post("/api/run-local", json={})
        log.write_text("Traceback (most recent call last):\nRuntimeError: boom\n",
                       encoding="utf-8")
        fake_popen[1].finish(1)
        s = client.get("/api/run-local/status").json()
        assert s["ok"] is False and s["merge_not_clean"] is False

    def test_cancel_terminates(self, client, fake_popen):
        client.post("/api/run-local", json={})
        r = client.post("/api/run-local/cancel")
        assert r.status_code == 200
        assert fake_popen[0].terminated is True
        assert r.json()["running"] is False

    def test_status_without_any_run(self, client, fake_popen):
        s = client.get("/api/run-local/status").json()
        assert s["running"] is False and s["exit_code"] is None and s["ok"] is None


class TestOrphanGuard:
    """Single-flight must survive a server restart: the orchestrate child keeps
    running (its stdout is a file), so a fresh server — empty _state — would
    otherwise let a SECOND concurrent full pipeline corrupt shared state. The
    pid file lets is_running()/start() detect and refuse the orphan."""

    @staticmethod
    def _write_lock(tmp_path, pid, age=0.0):
        import time
        (tmp_path / "local-run.pid").write_text(
            f"{pid} {time.time() - age}", encoding="utf-8")

    def test_status_reports_orphan_running(self, isolate_local_run, tmp_path):
        import subprocess, sys
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            self._write_lock(tmp_path, child.pid)    # live child, fresh timestamp
            s = local_run.status()
            assert s["running"] is True and s["exit_code"] is None
        finally:
            child.kill()

    def test_start_refuses_when_orphan_alive(self, isolate_local_run, tmp_path):
        import subprocess, sys
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            self._write_lock(tmp_path, child.pid)
            with pytest.raises(RuntimeError):
                local_run.start({})
        finally:
            child.kill()

    def test_dead_orphan_is_not_running(self, isolate_local_run, tmp_path):
        import subprocess, sys
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        self._write_lock(tmp_path, dead.pid)
        assert local_run.is_running() is False

    def test_stale_orphan_lock_is_reclaimed(self, isolate_local_run, tmp_path):
        # #3: a live but un-heartbeated lock older than max_age (a recycled pid)
        # must NOT wedge single-flight forever — is_running() reads it as free.
        import subprocess, sys
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            self._write_lock(tmp_path, child.pid, age=10 * 3600)   # 10h stale
            assert local_run.is_running() is False                 # reclaimable
        finally:
            child.kill()

    def test_fresh_server_ignores_stale_log(self, isolate_local_run, tmp_path):
        # #8: a brand-new server (empty _state, no live pid) must NOT parse the
        # leftover local-run.log from a previous lifetime and report a phantom
        # finished run's stages before anything has been launched.
        (tmp_path / "local-run.log").write_text(
            "[scrape] a\n[filter] b\n[batch-eval] c\n", encoding="utf-8")
        s = local_run.status()
        assert s["running"] is False
        assert s["stage"] is None
        assert s["stages_seen"] == []


class TestAddJobGuard:
    """Add-job mints the next report/tracker number in the server process while
    a local run's eval stage mints them in its subprocess — they must not
    overlap, or the numbering collides."""

    def test_add_job_refused_during_local_run(self, client, fake_popen):
        assert client.post("/api/run-local", json={}).status_code == 200
        r = client.post("/api/jobs/add", json={"url": "https://example.com/job"})
        assert r.status_code == 409
        r2 = client.post("/api/jobs/add-async", json={"url": "https://example.com/job"})
        assert r2.status_code == 409

    def test_refresh_refused_during_local_run(self, client, fake_popen):
        """Refresh replaces applications.md wholesale and renames report files;
        mid-run it would do that under the subprocess minting new ones — the
        same numbering collision, and the only one of these a REMOTE user can
        trigger, since refresh is reachable from the LAN and add-job is not."""
        assert client.post("/api/run-local", json={}).status_code == 200
        assert client.post("/api/refresh", json={}).status_code == 409


class TestRefreshVsLivenessSweep:
    """Refresh and the liveness sweep both rewrite applications.md, and refresh
    is the one a REMOTE user can trigger. It refuses rather than queueing: a
    drain runs for minutes and the caller is a browser, where a hung tab says
    nothing and a 409 says come back."""

    def test_refresh_refused_while_the_sweep_holds_the_lock(self, client):
        from pipeline.app import server
        assert server._recheck_lock.acquire(blocking=False)
        try:
            r = client.post("/api/refresh", json={})
            assert r.status_code == 409
            assert "liveness re-check" in r.json()["detail"]
        finally:
            server._recheck_lock.release()

    def test_the_lock_is_released_for_the_next_caller(self, client, monkeypatch):
        from pipeline.app import server
        monkeypatch.setattr(server.gh, "latest_successful_run", lambda *a, **k: None)
        assert client.post("/api/refresh", json={}).status_code == 404
        # ...and again, which a leaked lock would turn into a 409.
        assert client.post("/api/refresh", json={}).status_code == 404

    def test_a_sweep_between_its_progress_reports_is_still_running(self, client, monkeypatch):
        """The sweep holds the lock only while it reports progress, so taking
        the lock proved nothing: a Refresh or a Push landing between two
        reports replaced the tracker under the Discards being written."""
        from pipeline.app import server
        monkeypatch.setitem(server._recheck_state, "running", True)
        for route in ("/api/refresh", "/api/push-status"):
            r = client.post(route, json={})
            assert r.status_code == 409 and "liveness re-check" in r.json()["detail"], route

    def test_push_refused_while_the_sweep_holds_the_lock(self, client):
        from pipeline.app import server
        assert server._recheck_lock.acquire(blocking=False)
        try:
            assert client.post("/api/push-status", json={}).status_code == 409
        finally:
            server._recheck_lock.release()


class TestPushVsOtherTrackerWriters:
    """Push writes the tracker as Refresh does — its pull — and then some: the
    statuses of the roles only this board has, whose pending changes it then
    clears. A writer that read the tracker before that write and replaces it
    after erased them, so Push takes Refresh's guards."""

    def test_push_refused_during_local_run(self, client, fake_popen):
        from pipeline.app import data
        data.record_status_override("1", "Applied")
        assert client.post("/api/run-local", json={}).status_code == 200
        r = client.post("/api/push-status", json={})
        assert r.status_code == 409 and "local pipeline run" in r.json()["detail"]
        assert data.load_status_overrides() == {"1": "Applied"}

    def test_push_and_refresh_refused_during_a_work_order_build(self, client, monkeypatch):
        from pipeline.app import server
        monkeypatch.setattr(server, "_handoff_task", {"id": "x", "status": "running"})
        for route in ("/api/refresh", "/api/push-status"):
            r = client.post(route, json={})
            assert r.status_code == 409 and "work-order build" in r.json()["detail"], route


@pytest.fixture
def held_refresh(client, monkeypatch):
    """A Refresh held open in the middle of its pull, as the hourly one is for
    as long as `gh run download` takes: `enter()` starts it and returns once
    it is inside the core; the fixture lets it finish at teardown."""
    import threading
    from pipeline import state_sync
    from pipeline.app import server
    inside, release, out = threading.Event(), threading.Event(), {}

    def slow_refresh(career_ops, **kw):
        with state_sync.one_sync_at_a_time():
            inside.set()
            assert release.wait(10), "the test never let the Refresh finish"
            return {"run_id": 1}
    monkeypatch.setattr(state_sync, "refresh", slow_refresh)
    thread = threading.Thread(
        target=lambda: out.setdefault("r", TestClient(server.app, base_url="http://localhost").post("/api/refresh")))

    class Held:
        @staticmethod
        def enter():
            thread.start()
            assert inside.wait(5)
    yield Held
    release.set()
    if thread.is_alive() or out:
        thread.join(10)
        assert out["r"].status_code == 200, out["r"].text


class TestASyncInFlight:
    """While one Refresh or Push runs, every other writer of the tracker is
    refused — and told the writer actually in flight. The hourly Refresh holds
    the board for a whole download, and a person's Push in that window was told
    a liveness re-check was running, on a board that cannot start one."""

    def test_push_and_refresh_are_told_a_sync_is_running(self, client, held_refresh):
        from pipeline import state_sync
        from pipeline.app import data, server
        data.record_status_override("1", "Applied")
        held_refresh.enter()
        for route in ("/api/push-status", "/api/refresh"):
            r = client.post(route, json={})
            assert r.status_code == 409, route
            assert r.json()["detail"] == state_sync.SYNC_BUSY, route
        assert not server._recheck_state.get("running")
        assert data.load_status_overrides() == {"1": "Applied"}

    def test_the_recheck_status_does_not_wait_for_it(self, client, held_refresh):
        """The page asks on every load, hosted boards included; asked under
        the lock a sync holds, it waited out the whole pull."""
        import threading
        held_refresh.enter()
        out = {}
        t = threading.Thread(target=lambda: out.setdefault(
            "r", client.get("/api/recheck-liveness/status")))
        t.start()
        t.join(5)
        assert not t.is_alive(), "the status poll waited for the sync"
        assert out["r"].status_code == 200 and out["r"].json()["running"] is False

    def test_a_local_run_is_refused(self, client, fake_popen, held_refresh):
        held_refresh.enter()
        r = client.post("/api/run-local", json={})
        assert r.status_code == 409
        assert r.json()["detail"] == ("The board is syncing with the cloud right now — "
                                      "try again in a minute.")
        assert fake_popen == []

    def test_a_work_order_build_is_refused(self, client, monkeypatch, held_refresh):
        from pipeline.app import server
        ran = []
        monkeypatch.setattr(server.handoff, "run", lambda **kw: ran.append(kw) or 0)
        held_refresh.enter()
        r = client.post("/api/handoff/build", json={})
        assert r.status_code == 409
        assert r.json()["detail"] == ("The board is syncing with the cloud right now — "
                                      "try again in a minute.")
        assert ran == [] and server._handoff_task is None

    def test_a_sync_that_begins_while_a_build_starts_is_seen(self, client, monkeypatch):
        """Set, then check, from both sides: the build asks about a sync again
        once it has published itself, so a sync that slipped in after its first
        check — whose own check of the build came before the publish — cannot
        run beside it."""
        from pipeline.app import server
        ran, held = [], []
        monkeypatch.setattr(server.handoff, "run", lambda **kw: ran.append(kw) or 0)
        real = server._refuse_during_sync

        def first_check_then_a_sync_begins():
            real()
            if not held:
                sync = server._no_other_tracker_writer("refreshing")
                sync.__enter__()
                held.append(sync)
        monkeypatch.setattr(server, "_refuse_during_sync", first_check_then_a_sync_begins)
        try:
            r = client.post("/api/handoff/build", json={})
        finally:
            held[0].__exit__(None, None, None)
        assert r.status_code == 409, r.text
        assert ran == [] and server._handoff_task is None

    def test_a_sync_that_begins_while_a_local_run_starts_is_seen(self, client, fake_popen,
                                                                 monkeypatch):
        """run_local asks about a sync under the lock it starts the run under,
        after its other checks; a sync that began between them used to be
        missed, and the run started beside it."""
        from pipeline.app import server
        held = []
        real = server._handoff_running

        def handoff_check_then_a_sync_begins():
            if not held:
                held.append(None)
                sync = server._no_other_tracker_writer("pushing")
                sync.__enter__()
                held[0] = sync
            return real()
        monkeypatch.setattr(server, "_handoff_running", handoff_check_then_a_sync_begins)
        try:
            r = client.post("/api/run-local", json={})
        finally:
            if held and held[0] is not None:
                held[0].__exit__(None, None, None)
        assert r.status_code == 409, r.text
        assert fake_popen == []

    def test_a_sync_asks_about_a_local_run_after_counting_itself(self, client, fake_popen,
                                                                 monkeypatch):
        """The other side: a run started after the sync took its lock but
        before it counted itself is seen by the sync's own check."""
        from pipeline.app import server
        started = []
        real = server._recheck_running

        def recheck_check_then_a_run_starts():
            if not started:
                started.append(server.local_run.start({}))
            return real()
        monkeypatch.setattr(server, "_recheck_running", recheck_check_then_a_run_starts)
        r = client.post("/api/refresh", json={})
        assert r.status_code == 409 and "local pipeline run" in r.json()["detail"], r.text
        assert len(fake_popen) == 1
