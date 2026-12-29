"""Tests for the UI liveness-recheck trigger (server endpoints).

The recheck core (pipeline/recheck.py) is monkeypatched — these cover the server
glue: a single-flight background sweep with progress polling, mirroring the
run-local controls. The real fetch/mark logic is in test_recheck.py.

Design under test:
- POST /api/recheck-liveness: start a background tracker liveness sweep. 409 if
  one is already running or a local pipeline run is in progress. Returns the
  initial status.
- GET  /api/recheck-liveness/status: {running, checked, total, discarded, dead,
  done, ok}. `progress(checked, total, discarded)` from the core updates it live;
  on completion the final summary lands with done=True, ok=True.
"""

import importlib
import threading
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from pipeline import recheck as recheck_mod  # noqa: E402


_TRACKER = (
    "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
    "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
    "| 1 | 2026-06-01 | Acme | Engineer | 4.5/5 | Evaluated | ❌ | [001](reports/001.md) | "
    "https://www.linkedin.com/jobs/view/111 — strong fit |\n"
)


@pytest.fixture
def server_mod(tmp_path, monkeypatch):
    co = tmp_path / "career-ops"
    (co / "data").mkdir(parents=True)
    (co / "data" / "applications.md").write_text(_TRACKER, encoding="utf-8")
    monkeypatch.setenv("CAREER_OPS_PATH", str(co))
    from pipeline.app import server
    importlib.reload(server)
    # Default: no local run in progress (each test can override).
    monkeypatch.setattr(server.local_run, "is_running", lambda: False)
    return server


@pytest.fixture
def client(server_mod):
    return TestClient(server_mod.app, base_url="http://localhost")


def _wait_done(client, timeout=5.0):
    deadline = time.time() + timeout
    body = {}
    while time.time() < deadline:
        body = client.get("/api/recheck-liveness/status").json()
        if body.get("done"):
            return body
        time.sleep(0.02)
    return body


class TestRecheckTrigger:
    def test_starts_and_completes_with_summary(self, client, monkeypatch):
        def fake_run(career_ops, *, progress=None, **kw):
            if progress:
                progress(1, 1, 1)
            return {"checked": 1, "discarded": 1, "skipped": 0, "unconfirmed": 0,
                    "dead": [{"num": "1", "company": "Acme", "role": "Engineer",
                              "url": "https://www.linkedin.com/jobs/view/111",
                              "reason": "HTTP 404"}]}
        monkeypatch.setattr(recheck_mod, "run", fake_run)

        r = client.post("/api/recheck-liveness")
        assert r.status_code == 200
        assert r.json().get("running") is True

        done = _wait_done(client)
        assert done["done"] is True and done["ok"] is True
        assert done["checked"] == 1 and done["discarded"] == 1
        assert [d["num"] for d in done["dead"]] == ["1"]

    def test_single_flight_409(self, client, monkeypatch):
        release = threading.Event()

        def blocking_run(career_ops, *, progress=None, **kw):
            release.wait(timeout=5)
            return {"checked": 0, "discarded": 0, "skipped": 0, "unconfirmed": 0, "dead": []}
        monkeypatch.setattr(recheck_mod, "run", blocking_run)

        try:
            assert client.post("/api/recheck-liveness").status_code == 200
            # Wait until it's actually marked running, then a 2nd start is rejected.
            deadline = time.time() + 2
            while time.time() < deadline and not client.get(
                    "/api/recheck-liveness/status").json().get("running"):
                time.sleep(0.02)
            assert client.post("/api/recheck-liveness").status_code == 409
        finally:
            release.set()
        _wait_done(client)

    def test_refused_during_local_run(self, client, server_mod, monkeypatch):
        monkeypatch.setattr(server_mod.local_run, "is_running", lambda: True)
        # recheck.run must never be reached while a local run holds the tracker.
        monkeypatch.setattr(recheck_mod, "run",
                            lambda *a, **k: pytest.fail("recheck ran during a local pipeline run"))
        assert client.post("/api/recheck-liveness").status_code == 409

    def test_failure_reports_not_ok(self, client, monkeypatch):
        def boom(career_ops, *, progress=None, **kw):
            raise RuntimeError("network down")
        monkeypatch.setattr(recheck_mod, "run", boom)
        client.post("/api/recheck-liveness")
        done = _wait_done(client)
        assert done["done"] is True and done["ok"] is False

    def test_status_idle_before_any_run(self, client):
        body = client.get("/api/recheck-liveness/status").json()
        assert body.get("running") is False

    def test_idle_status_includes_throttled_and_deferred(self, client):
        """The idle shape must carry the throttled/deferred/unverifiable keys so
        the UI can render them before the first sweep returns a summary."""
        body = client.get("/api/recheck-liveness/status").json()
        assert body["throttled"] == 0
        assert body["deferred"] == 0
        assert body["unverifiable"] == 0

    def test_status_surfaces_throttled_deferred_unverifiable(self, client, monkeypatch):
        """A sweep must not look like a clean 'all open' run: throttled (no real
        read), deferred (budget-skipped) and unverifiable (site can't be checked,
        e.g. Glassdoor) all reach the UI status."""
        def fake_run(career_ops, *, progress=None, **kw):
            if progress:
                progress(2, 2, 0)
            return {"checked": 2, "discarded": 0, "skipped": 0, "unconfirmed": 0,
                    "dead": [], "throttled": 2, "deferred": 5, "unverifiable": 7}
        monkeypatch.setattr(recheck_mod, "run", fake_run)
        client.post("/api/recheck-liveness")
        done = _wait_done(client)
        assert done["throttled"] == 2
        assert done["deferred"] == 5
        assert done["unverifiable"] == 7

    def test_drain_error_surfaces_partial_counts(self, client, monkeypatch):
        """A mid-drain failure reports ok=False with the error, but still
        surfaces the partial checked/discarded the completed cycles achieved
        (and already wrote to disk) — not a zeroed 'failed' result."""
        def fake_drain(career_ops, *, progress=None, **kw):
            if progress:
                progress(50, None, 3)
            return {"checked": 50, "discarded": 3, "skipped": 0, "unconfirmed": 0,
                    "throttled": 0, "deferred": 0, "unverifiable": 0,
                    "dead": [{"num": "7", "company": "Acme", "role": "Eng",
                              "url": "u", "reason": "HTTP 404"}],
                    "error": "disk full"}
        monkeypatch.setattr(recheck_mod, "drain", fake_drain)
        client.post("/api/recheck-liveness")
        done = _wait_done(client)
        assert done["ok"] is False
        assert done["error"] == "disk full"
        assert done["checked"] == 50 and done["discarded"] == 3   # partial work surfaced
        assert [d["num"] for d in done["dead"]] == ["7"]

    def test_ui_drains_multi_cycle_when_over_budget(self, client, monkeypatch):
        """The UI sweep drains: when the backlog exceeds the budget it runs
        budgeted cycles until covered and surfaces the CUMULATIVE result — so a
        >budget backlog is fully gone through, not left at 100-checked /
        hundreds-deferred. Driven by run() returning a full-budget first sweep
        then an under-budget second sweep (drain's stop signal)."""
        seq = iter([
            {"checked": 100, "discarded": 2, "unconfirmed": 3, "throttled": 0,
             "deferred": 400, "skipped": 0,
             "dead": [{"num": "1", "company": "A", "role": "R", "url": "u1", "reason": "x"},
                      {"num": "2", "company": "B", "role": "R", "url": "u2", "reason": "x"}]},
            {"checked": 20, "discarded": 1, "unconfirmed": 1, "throttled": 0,
             "deferred": 0, "skipped": 0,
             "dead": [{"num": "3", "company": "C", "role": "R", "url": "u3", "reason": "x"}]},
        ])
        monkeypatch.setattr(recheck_mod, "run", lambda co, **kw: next(seq))
        monkeypatch.setattr(recheck_mod.time, "sleep", lambda *_: None)
        client.post("/api/recheck-liveness")
        done = _wait_done(client)
        assert done["done"] and done["ok"]
        assert done["checked"] == 120                      # 100 + 20 across two cycles
        assert done["discarded"] == 3
        assert [d["num"] for d in done["dead"]] == ["1", "2", "3"]
        assert done["unconfirmed"] == 4                    # cumulative 3 + 1 (not last-cycle 1)
        assert done["deferred"] == 0                       # final sweep underfilled → none still due


class TestRecheckBesideASync:
    """A Refresh or Push holds _recheck_lock for its whole run. The route used
    to WAIT for it — on a hosted board, behind a proxy that gives up after five
    minutes, a press during the hourly Refresh was a gateway timeout while the
    sweep then started anyway. It is refused at once now, saying why."""

    def test_a_press_during_a_sync_is_refused_at_once(self, client, server_mod, monkeypatch):
        monkeypatch.setattr(recheck_mod, "drain",
                            lambda *a, **k: pytest.fail("a sweep started beside a sync"))
        assert server_mod._recheck_lock.acquire(blocking=False)
        monkeypatch.setattr(server_mod, "_sync_in_flight", True)
        try:
            started = time.monotonic()
            r = client.post("/api/recheck-liveness")
            assert time.monotonic() - started < 2
        finally:
            server_mod._recheck_lock.release()
        assert r.status_code == 409
        assert r.json()["detail"] == server_mod._BOARD_SYNCING
        assert client.get("/api/recheck-liveness/status").json()["running"] is False

    def test_a_server_that_cannot_check_says_so(self, client, server_mod, monkeypatch):
        """features.recheck's sentence, as the page shows on the click."""
        monkeypatch.setattr(server_mod.features, "_importable", lambda module: False)
        monkeypatch.setattr(recheck_mod, "drain", lambda *a, **k: pytest.fail("started"))
        r = client.post("/api/recheck-liveness")
        assert r.status_code == 503
        assert "requests isn't installed" in r.json()["detail"]


class TestRecheckWorker:
    def test_it_reads_the_board_as_the_board_shows_it(self, client, server_mod, monkeypatch):
        """The pending and pushed statuses the board overlays, so a status a
        person set is never Discarded over."""
        seen = {}

        def fake_drain(career_ops, *, progress=None, **kw):
            seen.update(kw)
            return {"checked": 0, "discarded": 0, "dead": []}
        monkeypatch.setattr(recheck_mod, "drain", fake_drain)
        client.post("/api/recheck-liveness")
        _wait_done(client)
        assert seen["overlay"] is server_mod.state_sync.effective_statuses

    def test_the_indeed_roles_it_left_are_counted(self, client, monkeypatch):
        monkeypatch.setattr(recheck_mod, "drain", lambda co, **kw: {
            "checked": 3, "discarded": 0, "dead": [], "indeed_unchecked": 4})
        assert client.get("/api/recheck-liveness/status").json()["indeed_unchecked"] == 0
        client.post("/api/recheck-liveness")
        assert _wait_done(client)["indeed_unchecked"] == 4

    @pytest.mark.parametrize("where", ["raised", "reported"])
    def test_a_hosted_board_says_a_sentence_and_logs_the_text(self, client, server_mod,
                                                              monkeypatch, capsys, where):
        """The status poll is an open read, so on a hosted board anyone with the
        password reads it: the exception's text goes to the log instead."""
        monkeypatch.setenv(server_mod.UI_REMOTE_OWNER_ENV, "octo-cat")
        text = "HTTPSConnectionPool(host='www.linkedin.com'): Max retries exceeded"

        def failing(career_ops, **kw):
            if where == "raised":
                raise RuntimeError(text)
            return {"checked": 5, "discarded": 2, "dead": [], "error": text}
        monkeypatch.setattr(recheck_mod, "drain", failing)
        client.post("/api/recheck-liveness")
        done = _wait_done(client)
        assert done["ok"] is False and done["error"] == server_mod._RECHECK_FAILED_HOSTED
        assert text in capsys.readouterr().out

    def test_the_hosted_sentence_claims_nothing_was_kept(self, client, server_mod,
                                                         monkeypatch):
        """It is said of every failure, one before the first role included
        (the real drain, its first sweep failing as an unreadable state file
        does), and the sweep that fails keeps none of its own verdicts. What
        was kept is the Discards already written, which the page adds from
        `discarded`; a sentence saying "what it found so far is saved" was
        false here."""
        monkeypatch.setenv(server_mod.UI_REMOTE_OWNER_ENV, "octo-cat")

        def unreadable_state(*a, **kw):
            raise IsADirectoryError(21, "Is a directory", "data/recheck-state.tsv")
        monkeypatch.setattr(recheck_mod, "run", unreadable_state)
        client.post("/api/recheck-liveness")
        done = _wait_done(client)
        assert done["ok"] is False and done["checked"] == 0 and done["discarded"] == 0
        assert done["error"] == server_mod._RECHECK_FAILED_HOSTED
        assert not any(word in done["error"] for word in ("saved", "kept", "so far"))

    def test_locally_the_text_is_the_error(self, client, monkeypatch):
        monkeypatch.setattr(recheck_mod, "drain",
                            lambda co, **kw: (_ for _ in ()).throw(RuntimeError("network down")))
        client.post("/api/recheck-liveness")
        assert _wait_done(client)["error"] == "network down"
