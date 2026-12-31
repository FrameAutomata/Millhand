"""pipeline/app/tasks.py: the background tasks the page polls. FastAPI-free,
so these run without the UI's dependencies."""

import subprocess
import sys
import threading
from pathlib import Path

from pipeline.app import tasks

ROOT = Path(__file__).resolve().parent.parent


def _clock():
    t = {"now": 100.0}
    return t, (lambda: t["now"])


class TestRegistry:
    def test_a_task_runs_through_its_steps_to_a_result(self):
        t, clock = _clock()
        reg = tasks.Registry(clock=clock)
        tid = reg.create("kit", "abc")
        assert reg.get(tid) == {"kind": "kit", "key": "abc", "status": "pending",
                                "steps": [], "elapsed": 0.0}
        reg.step(tid, "Reading your profile")
        t["now"] += 2.5
        reg.step(tid, "Writing your cover letter")
        got = reg.get(tid)
        assert got["steps"] == ["Reading your profile", "Writing your cover letter"]
        assert got["elapsed"] == 2.5
        reg.finish(tid, {"resume": "tailored"})
        t["now"] += 60
        done = reg.get(tid)
        assert done["status"] == "done" and done["result"] == {"resume": "tailored"}
        assert done["elapsed"] == 2.5                     # frozen when it finished

    def test_a_failure_carries_its_sentence(self):
        reg = tasks.Registry()
        tid = reg.create("kit", "abc")
        reg.fail(tid, "The AI couldn't do it.")
        assert reg.get(tid)["status"] == "error"
        assert reg.get(tid)["error"] == "The AI couldn't do it."

    def test_an_ended_task_stays_as_it_ended(self):
        reg = tasks.Registry()
        tid = reg.create("kit", "abc")
        reg.finish(tid, 1)
        reg.fail(tid, "late")
        reg.step(tid, "late step")
        assert reg.get(tid)["status"] == "done" and reg.get(tid)["steps"] == []

    def test_unknown_and_another_kinds_ids_are_none(self):
        reg = tasks.Registry()
        tid = reg.create("kit", "abc")
        assert reg.get("nope") is None
        assert reg.get(tid, kind="prep") is None
        assert reg.get(tid, kind="kit")["kind"] == "kit"
        reg.step("nope", "x")
        reg.finish("nope", 1)                             # an unknown id is ignored

    def test_pending_for_finds_the_running_task_for_a_key(self):
        reg = tasks.Registry()
        tid = reg.create("kit", "abc")
        assert reg.pending_for("kit", "abc") == tid
        assert reg.pending_for("kit", "other") is None
        assert reg.pending_for("prep", "abc") is None
        reg.finish(tid, None)
        assert reg.pending_for("kit", "abc") is None

    def test_a_copy_is_handed_out(self):
        reg = tasks.Registry()
        tid = reg.create("kit", "abc")
        reg.get(tid)["steps"].append("forged")
        assert reg.get(tid)["steps"] == []

    def test_finished_tasks_are_bounded_and_running_ones_never_dropped(self):
        reg = tasks.Registry(kept=3)
        running = reg.create("kit", "still-going")
        ids = [reg.create("kit", str(i)) for i in range(5)]
        for tid in ids:
            reg.finish(tid, None)
        assert [reg.get(t) is not None for t in ids] == [False, False, True, True, True]
        assert reg.get(running)["status"] == "pending"

    def test_discard_forgets_a_task_that_never_ran(self):
        reg = tasks.Registry()
        tid = reg.create("kit", "abc")
        reg.discard(tid)
        assert reg.get(tid) is None and reg.pending_for("kit", "abc") is None

    def test_threads_can_share_it(self):
        reg = tasks.Registry(kept=1000)
        ids = []

        def work():
            for _ in range(50):
                tid = reg.create("kit", "k")
                reg.step(tid, "s")
                reg.finish(tid, None)
                ids.append(tid)
        threads = [threading.Thread(target=work) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        assert len(ids) == 200 and all(reg.get(t)["status"] == "done" for t in ids)


def test_importable_without_the_ui_dependencies():
    probe = ("import sys\n"
             "for m in ('fastapi', 'pydantic', 'starlette'):\n"
             "    sys.modules[m] = None\n"
             "from pipeline.app import tasks\n"
             "tasks.Registry().create('kit', 'k')\n")
    res = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_running_is_said_of_one_kind_until_it_ends():
    registry = tasks.Registry()
    task_id = registry.create("application", "greenhouse-1")
    assert registry.running("application") and not registry.running("kit")
    registry.finish(task_id, {})
    assert not registry.running("application")
