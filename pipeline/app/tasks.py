"""Background tasks the page starts and then polls: one registry per server.

A task is started by a fixed-path POST that answers its id at once, runs on a
thread, and is read back by the one poll route (`GET /api/tasks/{task_id}`):
its kind, whether it is still running, the named steps it has reached, how long
it has run, and then its result or the sentence saying why it failed. Three
kinds: an apply kit's build, interview prep, and an application being got
ready, filled in or sent (one Auto sends runs on the server's own loop, with
no POST). Add-Job keeps its own store, because it shares a lock with the
tracker slot and the sync count.

`key` is the feature's own name for what the task is about — the kit key of a
posting, the file a prep is written to; never a tracker number, since a
Refresh renumbers the rows only this board has — so a second request for the
same thing finds the task already running for it (`pending_for`).

Bounded: the page stops polling a task once it finishes, so the newest KEPT
finished tasks are kept and older ones dropped, while a running task is never
dropped. An unknown id, or a dropped one, is None, which the poll route answers
404 and the page reads as "lost track of it". Stdlib only and FastAPI-free:
every method is a few dict operations under one lock, the innermost lock any
caller takes.
"""
from __future__ import annotations

import copy
import threading
import time
import uuid

PENDING = "pending"
DONE = "done"
ERROR = "error"


class Registry:
    def __init__(self, kept: int = 20, *, clock=time.monotonic):
        self._kept = kept
        self._clock = clock
        self._lock = threading.Lock()
        # Ordered by when each task last changed: what is evicted first.
        self._tasks: dict[str, dict] = {}

    def create(self, kind: str, key: str = "") -> str:
        """Start a pending task of `kind` about `key`; its id."""
        task_id = str(uuid.uuid4())
        with self._lock:
            self._tasks[task_id] = {"kind": kind, "key": key, "status": PENDING,
                                    "steps": [], "started": self._clock()}
        return task_id

    def step(self, task_id: str, label: str) -> None:
        """Record that the task has reached the step `label` (the steps so far
        are what the page shows). A finished or unknown task is left alone."""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is not None and task["status"] == PENDING:
                task["steps"].append(label)

    def finish(self, task_id: str, result) -> None:
        self._end(task_id, DONE, result=result)

    def fail(self, task_id: str, error: str) -> None:
        """End the task with `error`, the sentence the page shows."""
        self._end(task_id, ERROR, error=error)

    def _end(self, task_id: str, status: str, **fields) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task["status"] != PENDING:
                return
            del self._tasks[task_id]
            task.update(status=status, elapsed=self._clock() - task["started"], **fields)
            self._tasks[task_id] = task          # re-inserted: the newest change
            finished = [k for k, v in self._tasks.items() if v["status"] != PENDING]
            for k in finished[:-self._kept] if self._kept else finished:
                del self._tasks[k]

    def get(self, task_id: str, kind: str | None = None) -> dict | None:
        """A copy of the task, with `elapsed` seconds so far; None when it is
        unknown, dropped, or of another kind than `kind` asks for."""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or (kind is not None and task["kind"] != kind):
                return None
            out = copy.deepcopy(task)
        if out["status"] == PENDING:
            out["elapsed"] = self._clock() - out["started"]
        out.pop("started", None)
        return out

    def pending_for(self, kind: str, key: str) -> str | None:
        """The id of the running task of `kind` about `key`, if there is one."""
        with self._lock:
            return next((tid for tid, t in self._tasks.items()
                         if t["status"] == PENDING and t["kind"] == kind and t["key"] == key),
                        None)

    def running(self, kind: str) -> bool:
        """Is any task of `kind` running?"""
        with self._lock:
            return any(t["status"] == PENDING and t["kind"] == kind for t in self._tasks.values())

    def discard(self, task_id: str) -> None:
        """Forget a task that never started running (its thread could not start)."""
        with self._lock:
            self._tasks.pop(task_id, None)
