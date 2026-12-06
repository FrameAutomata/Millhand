"""Push and Refresh: where local tracker state meets the cloud's.

Refresh pulls the daily's newest `pipeline-output-*` artifact and merges it
into the local career-ops (cloud wins for shared rows; local-only rows are
kept). Push sends the pending status overrides — kanban drags, the re-check's
Discards, handoff outcomes — to the cloud tracker by dispatching
edit-tracker.yml, after the same pull, so they resolve against current cloud
row numbers; a change to a row the cloud tracker does not have (an Add-Job, a
local run) is written into the local tracker instead, since edit-tracker.yml
applies a payload by row number alone and a local-only row's number names
someone else's row there, or none (#254).

Both were route bodies in the FastAPI module, so nothing but the UI could sync.
They live here, FastAPI-free on purpose (`tests/test_state_sync.py` imports
this in a fresh interpreter with fastapi, pydantic and markdown blocked), so a
caller outside the UI — a CLI verb, the git transport (#211) — runs the code
the buttons run. The routes in pipeline/app/server.py are wrappers: they keep
the UI's own guards (refuse during another sync, a local run, a re-check
sweep, a work-order build or an Add-Job) and turn a SyncError into an
HTTPException with the same status and detail.
"""

import contextlib
import json
import shutil
import threading
from pathlib import Path

from pipeline._batch_common import acquire_process_lock, atomic_write_text, release_process_lock
from pipeline.app import data, gh

ROOT = Path(__file__).resolve().parent.parent

# Scratch dir where `gh run download` drops an artifact before it is merged
# into the local career-ops. Gitignored, and WIPED before every download — which
# is why conftest redirects it for every test: a Push or Refresh test reaching
# this path would rmtree the developer's real one.
UI_CACHE = ROOT / ".ui-cache" / "latest"

# Cloud workflow filenames (must match .github/workflows/*.yml).
DAILY_WORKFLOW = "daily-pipeline.yml"
EDIT_WORKFLOW = "edit-tracker.yml"

# The daily uploads the `pipeline-output-*` artifact; Refresh and Push pull its
# newest successful run. A list because latest_successful_run takes several.
PIPELINE_WORKFLOWS = [DAILY_WORKFLOW]

# Overrides dispatched to the cloud but not yet in a pipeline artifact:
# {num: status}, or {num: {status, note}} for a by-hand mark
# (data.pushed_overlay_value). Overlaid on every job load (apply_pushed_overlay) so a pushed
# status survives Refresh and restarts, and self-cleaned entry by entry once an
# artifact shows it.
PUSHED_OVERRIDES_FILE = ROOT / ".ui-cache" / "pushed-overrides.json"

# The cloud tracker as of the last pull that brought one: the artifact's
# data/applications.md, copied out because UI_CACHE is wiped before every
# download (and gh nests the artifact a directory down), so a download that
# failed after the wipe used to leave nothing to tell cloud rows from local
# ones by. An offline Push resolves against it (data.plan_push) — a Push that
# pulled resolves against the tracker its own pull merged — since the merged
# local tracker cannot say which of its rows the cloud has; and the next pull's
# carry reads it as the cloud's previous word (data.person_status_carryovers).
# Written only once the merge has written, so it is never AHEAD of the local
# tracker: ahead, a merge that failed part-way left numbers here that name
# other rows locally, which an offline Push then dispatched and the pushed
# overlay painted on the wrong role. Nor may it be left BEHIND: an older copy
# reads the cloud rows this pull brought as this board's own, so a Push would
# save their changes here instead of sending them, and the next Refresh's
# cloud-wins would undo every one the carry does not keep (a person's SKIP,
# an evaluator-Skip lift). So a pull whose write fails deletes it instead,
# and says so: with none, an offline Push refuses and keeps everything, and
# the next pull's carry, with no previous word to read, treats every status
# it would carry as this board's — as on the first pull after an upgrade.
CLOUD_TRACKER_FILE = ROOT / ".ui-cache" / "cloud-applications.md"

# Receipts for the changes a Push saved into the local tracker (the rows the
# cloud does not have): {key: record}, anchored to the row each landed on.
# Push clears those pending changes, which leaves the tracker cell the only
# copy, and a writer that read applications.md before Push's write and
# replaces it after — a re-check sweep, a handoff build, a merge, in this
# process or another — would erase it for good. So each stays here until the
# next pull's pre-merge read sees its row carry it (data.settle_local_saves);
# one whose row was overwritten goes back to pending, for the next Push.
SAVED_OVERRIDES_FILE = ROOT / ".ui-cache" / "saved-overrides.json"

# One Push or Refresh at a time, across threads and processes. Both pull into
# the one UI_CACHE, wiping it first, and both rewrite applications.md — and a
# Push now writes Status cells of its own (the local-only rows) and clears the
# overrides it wrote, so a Refresh merging from a tracker it read before that
# write would replace the file and lose the only copy of those statuses. A
# second caller is REFUSED, as the Refresh route refuses during a re-check: an
# hourly timer tries again next hour, and a person is told to try in a minute.
# The thread lock serializes this process (acquire_process_lock treats its own
# pid as reclaimable) and the lock file the rest; MAX_AGE outlasts a pull's
# download timeout, so only a hung holder is ever reclaimed.
SYNC_LOCK_FILE = ROOT / ".ui-cache" / "sync.lock"
_SYNC_LOCK_MAX_AGE = 900.0
_sync_lock = threading.Lock()
SYNC_BUSY = "A Refresh or Push is already running — try again in a minute."


class SyncError(Exception):
    """A Push or Refresh that could not do what was asked. `status` is the
    HTTP-style code the UI route answers with — 400 nothing to push, 404 no
    successful run yet, 409 no tracker to update (or none pulled from the
    cloud yet, or another sync running), 500 the pending changes could not be
    saved, 502 gh failed — so another caller can tell the cases apart; `detail`
    is the message for the person."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def load_pushed_overrides() -> dict:
    return data.load_status_overrides(PUSHED_OVERRIDES_FILE)


def apply_pushed_overlay(rows: list[dict]) -> None:
    """Show each pushed status on its row until an artifact catches up, and
    drop the entries an artifact has caught up with."""
    pushed = load_pushed_overrides()
    if not pushed:
        return
    caught_up: dict[str, object] = {}
    for row in rows:
        num = str(row.get("num"))
        if num not in pushed:
            continue
        value = pushed[num]
        status, note = data.override_status(value), data.override_note(value)
        # An entry carrying a Notes mark is caught up only once the row carries
        # the mark too: a by-hand Skip lift (#183) sets the status the row
        # already has, so status alone would drop it at once and the tag would
        # come back until the next artifact.
        if row.get("status_canonical") == status and (not note
                                                      or data.note_landed(row.get("notes"), note)):
            caught_up[num] = value
            continue
        row["status"] = status
        row["status_canonical"] = status
        data.apply_override_note(row, note)
    if caught_up:
        # Re-read under the lock and drop only what this load saw caught up, so
        # a Push landing in between keeps the entry it just wrote.
        with data.editing_overrides(PUSHED_OVERRIDES_FILE) as pushed:
            for num, value in caught_up.items():
                if pushed.get(num) == value:
                    del pushed[num]


@contextlib.contextmanager
def one_sync_at_a_time():
    """Hold SYNC_LOCK_FILE for one Push or Refresh, or raise SyncError(409) —
    or for anything else that must not overlap one (the start-over reset,
    which deletes the files a sync writes). A lock file that cannot be written
    at all is not a refusal: the sync goes ahead unlocked, as it did before
    the lock existed."""
    if not _sync_lock.acquire(blocking=False):
        raise SyncError(409, SYNC_BUSY)
    try:
        try:
            held = acquire_process_lock(SYNC_LOCK_FILE, max_age=_SYNC_LOCK_MAX_AGE)
        except OSError:
            held = None
        if held is False:
            raise SyncError(409, SYNC_BUSY)
        try:
            yield
        finally:
            if held:
                release_process_lock(SYNC_LOCK_FILE)
    finally:
        _sync_lock.release()


@contextlib.contextmanager
def _editing_before_the_merge(path: Path | None = None):
    """data.editing_overrides(strict=True), its OSError a SyncError(500): a
    pull's edits must be saved before its merge writes (_carry_overrides)."""
    try:
        with data.editing_overrides(path, strict=True) as overrides:
            yield overrides
    except OSError as e:
        raise SyncError(500, f"Couldn't save the pending status changes ({e}) — the "
                             "tracker was left as it was; try again.") from e


def _carry_overrides(local_md: str, cloud_md: str) -> dict:
    """Settle the override files against the merge about to happen, BEFORE it
    is written: this pull is the only one that sees the local tracker as it
    was, and the merge overwrites it. Returns {"carried", "requeued"}: the
    statuses carried (3) and the changes put back as pending (2 and 4).

      1. A bare (number-only) override gets the identity of the row at its
         number now, before the merge renumbers the rows the cloud lacks.
      2. A pushed-overlay entry whose number names another row in the new cloud
         tracker goes back to pending, anchored to the row it was shown on
         (data.pushed_off_their_row).
      3. A person's status on a row the cloud now has too, at only the
         pipeline's status, is queued as pending (data.person_status_carryovers)
         — unless the row already has a pending or pushed change (a pushed one
         is how a person's own revert reads in the artifact that shows it), or
         the last pulled cloud tracker already held that status for the role,
         which makes the cloud's move away from it another writer's (a second
         board on the same copy, a hand-run Edit Tracker), not this board's to
         undo.
      4. A Push's local-save receipt (SAVED_OVERRIDES_FILE) is settled: its row
         carrying the status (and the Notes mark saved with it) confirms it,
         and a row that lost it since gets it back as pending
         (data.settle_local_saves).

    "Already has a pending change" (2, 3 and 4 alike) means one the board
    places on that row (data.queue_carried), never one on a same-titled req,
    since every entry judged here is settled below whether it was queued or
    not.

    Raises SyncError(500), leaving the tracker unmerged, when any of the three
    files cannot be saved: what this settles exists nowhere else once the
    merge has written — the merge renumbers the rows a pending change or a
    receipt is judged by, and makes the local row at a pushed entry's number
    the cloud's, so nothing could tell that entry is off its row again."""
    local_rows = data.parse_applications_text(local_md)
    cloud_rows = data.parse_applications_text(cloud_md)
    # The PREVIOUS pull's cloud tracker: this one's is written after the merge.
    try:
        previous_md = CLOUD_TRACKER_FILE.read_text(encoding="utf-8")
    except OSError:
        previous_md = ""
    previous = data.parse_applications_text(previous_md) if previous_md.strip() else None
    pushed = load_pushed_overrides()
    off = data.pushed_off_their_row(pushed, local_rows, cloud_rows)
    off_keys = {key for key, _, _ in off}
    taken_back = [(key, row, value) for key, row, value in off if value is not None]
    saved = data.load_status_overrides(SAVED_OVERRIDES_FILE)
    restored = data.settle_local_saves(saved, local_rows)
    carries = []
    for row, value in data.person_status_carryovers(local_rows, cloud_rows,
                                                    previous_rows=previous):
        num = str(row["num"]).strip()
        if num not in pushed or num in off_keys:
            carries.append((num, row, value))
    queued: dict[str, list] = {"taken back": [], "restored": [], "carried": []}
    if taken_back or restored or carries or any(
            data.override_identity(v) is None for v in data.load_status_overrides().values()):
        with _editing_before_the_merge() as overrides:
            for key in data.stamp_bare_overrides(overrides, local_rows):
                print(f"[sync] dropped a pending status for #{key}: no row has that number")
            # In this order, since a row that already has a pending change
            # keeps it (queue_carried): what the person was shown first. The
            # first two are on rows of the local tracker, the carries on the
            # cloud's, and each is judged by where its own tracker's locator
            # places what is pending.
            on_local = data.row_locator(local_rows)
            queued["taken back"] = data.queue_carried(overrides, taken_back, on_local)
            queued["restored"] = data.queue_carried(overrides, restored, on_local)
            queued["carried"] = data.queue_carried(overrides, carries,
                                                   data.row_locator(cloud_rows))
    why = {"taken back": "a Push sent it under a number the cloud has given another role",
           "restored": "it was overwritten in the tracker after Push saved it on this board",
           "carried": "the cloud's copy of the role shows only the pipeline's status"}
    for kind, values in queued.items():
        for value in values:
            company, role = data.override_identity(value) or ("?", "?")
            print(f"[sync] {data.override_status(value)} on {company} — {role} is pending "
                  f"again: {why[kind]}. Push sends it.")
    # Each file only after the pending map holds what it gives back, and only
    # an entry still holding the value judged here.
    for path, done in ((SAVED_OVERRIDES_FILE, saved),
                       (PUSHED_OVERRIDES_FILE, {key: pushed.get(key) for key in off_keys})):
        if done:
            with _editing_before_the_merge(path) as now:
                for key, value in done.items():
                    if now.get(key) == value:
                        del now[key]
    return {"carried": len(queued["carried"]),
            "requeued": len(queued["taken back"]) + len(queued["restored"])}


def _pull(run: dict, career_ops: Path) -> dict:
    """Download `run`'s artifact into a fresh UI_CACHE and merge it into the
    local career-ops. Raises gh.GhError; local is only written once the
    download has succeeded. The summary carries the cloud tracker it merged
    (`cloud_md`, "" when the artifact had none) and, when CLOUD_TRACKER_FILE
    could not be written, a `warning` for the person."""
    # Emptied here, raising, although gh.download_artifact empties it too: that
    # one ignores errors, so a file something holds open would survive into a
    # `gh run download` "file exists" GhError — which Push reads as offline,
    # pushing against a stale tracker with no sign its clobber guard was skipped.
    if UI_CACHE.exists():
        shutil.rmtree(UI_CACHE)
    artifact = gh.download_artifact(run["databaseId"], UI_CACHE)
    cloud_apps = artifact / "data" / "applications.md"
    cloud_md = cloud_apps.read_text(encoding="utf-8") if cloud_apps.exists() else ""
    settled = {"carried": 0, "requeued": 0}
    # An artifact with no usable tracker is skipped by the merge too
    # (sync_pulled_tracker), so it carries nothing and replaces no snapshot.
    if cloud_md.strip():
        local_apps = career_ops / "data" / "applications.md"
        local_md = local_apps.read_text(encoding="utf-8") if local_apps.exists() else ""
        settled = _carry_overrides(local_md, cloud_md)
    summary = {**data.sync_pulled_tracker(artifact, career_ops), **settled, "cloud_md": cloud_md}
    # After the merge, never before; and never left behind (CLOUD_TRACKER_FILE).
    if cloud_md.strip():
        try:
            atomic_write_text(CLOUD_TRACKER_FILE, cloud_md)
        except OSError as e:
            try:
                CLOUD_TRACKER_FILE.unlink(missing_ok=True)
                after = ("until the next Refresh that can save it, Push sends changes only "
                         "while it can reach GitHub")
            except OSError:
                after = ("and the older copy could not be removed either, so until a Refresh "
                         "saves it, an offline Push may keep the newest roles' changes on "
                         "this board instead of sending them")
            summary["warning"] = (f"Couldn't save a copy of the cloud tracker ({e}) — {after}.")
            print(f"[sync] {summary['warning']}")
    return summary


def refresh(career_ops: Path) -> dict:
    """Merge the newest successful pipeline artifact into `career_ops`
    (offline-first: the merged tracker lives durably in local, so it survives
    restarts and offline periods). A gh/credits error leaves local intact."""
    with one_sync_at_a_time():
        try:
            run = gh.latest_successful_run(PIPELINE_WORKFLOWS)
            if run is None:
                raise SyncError(404, "No successful pipeline runs found yet.")
            summary = _pull(run, career_ops)
        except gh.GhError as e:
            # Offline / no credits: keep the last-synced local tracker untouched.
            raise SyncError(502, f"{e} — showing last-synced local data.") from e
    return {
        "run_id": run["databaseId"],
        "created_at": run.get("createdAt"),
        "title": run.get("displayTitle"),
        "rows": summary["rows"],
        "renamed_reports": len(summary["renames"]),
        "kept_statuses": summary["carried"],
        "requeued": summary["requeued"],
        **({"warning": summary["warning"]} if summary.get("warning") else {}),
    }


def push_pending(career_ops: Path) -> dict:
    """Push pending status changes to the cloud tracker via edit-tracker.

    Clobber guard: first pull the latest pipeline artifact and MERGE it into
    the local tracker (so rows the pipeline added since the last Refresh are
    present), then plan each pending override against the CLOUD tracker that
    pull brought (data.plan_push): a row the cloud has is dispatched as
    {num: status} — {num: {status, note}} for a re-check Discard or a merge
    reopen, whose Notes mark must reach the cloud too (#163) — and a row it
    does not have is written into the local tracker instead, never
    dispatched, with a receipt until the next pull (SAVED_OVERRIDES_FILE).
    Offline (no runs / gh error) → the last pulled cloud tracker
    (CLOUD_TRACKER_FILE); none at all → nothing is sent and everything is
    kept, since nothing can be told to be a cloud row.

    The pull rewrites applications.md and renames reports exactly as refresh()
    does, and the local saves write it too, so a caller owes it the same
    guards as Refresh (the routes' `_no_other_tracker_writer`, which refuses
    during a local run, a re-check sweep, a work-order build or an Add-Job,
    and keeps each of those from starting while it runs). It holds the sync
    lock, against a Refresh."""
    if not data.load_status_overrides():
        raise SyncError(400, "No pending status changes to push.")
    with one_sync_at_a_time():
        return _push(career_ops)


def _push(career_ops: Path) -> dict:
    local_apps = career_ops / "data" / "applications.md"

    # Offline (no runs / gh error) → plan against the last pulled cloud
    # tracker (CLOUD_TRACKER_FILE); the local tracker stays as the last merge
    # wrote it. Online → against the one this pull merged, whether or not its
    # copy could be saved.
    base_source = "local"
    pulled: dict = {}
    try:
        run = gh.latest_successful_run(PIPELINE_WORKFLOWS)
        if run is not None:
            pulled = _pull(run, career_ops)
            base_source = "refreshed"
    except gh.GhError:
        pass  # offline — CLOUD_TRACKER_FILE is whatever the last pull left

    if not local_apps.exists():
        raise SyncError(409, "No applications.md to update (run the pipeline so the tracker exists).")
    cloud_md = pulled.get("cloud_md") or ""
    if not cloud_md.strip():
        try:
            cloud_md = CLOUD_TRACKER_FILE.read_text(encoding="utf-8")
        except OSError:
            cloud_md = ""
    # Read AFTER the pull, which may have stamped, carried or re-queued entries:
    # a snapshot from before it would resolve keys the merge has since moved,
    # and clear nothing it meant to.
    overrides = data.load_status_overrides()
    if not cloud_md.strip():
        n = len(overrides)
        raise SyncError(409, f"This board has no copy of the cloud tracker (it hasn't pulled one, "
                             f"or couldn't save the last), so it can't tell which roles the cloud "
                             f"has — nothing was sent, and your {n} "
                             f"change{'' if n == 1 else 's'} {'is' if n == 1 else 'are'} kept. "
                             "Refresh once the daily pipeline has run, then Push again.")

    plan = data.plan_push(local_apps.read_text(encoding="utf-8"), cloud_md, overrides)
    # Rows the cloud does not have (no cloud row is the same role, data._in_tracker):
    # their status lives in the local tracker, whose local-only rows every
    # Refresh keeps with their cells, by that same test. Written first,
    # and whatever the dispatch then does, since they never ride in it; and
    # never into the pushed overlay, which is keyed by cloud numbers. A row the
    # cloud HAS is not written here: for it the file is the last-synced cloud
    # mirror, and its pending edit lives in the pushed overlay (below) until a
    # cloud run incorporates it — written here, it would self-clean at once and
    # then vanish when the next Refresh's cloud-wins reverted the row. Cleared
    # only once a receipt holds it (SAVED_OVERRIDES_FILE); without one it stays
    # pending, in the file too, and the next Push saves it again.
    saved = data.write_local_statuses(local_apps, plan["local"])
    if saved:
        try:
            data.note_local_saves(SAVED_OVERRIDES_FILE, local_apps,
                                  [(key, overrides[key]) for key in saved])
        except OSError as e:
            print(f"[sync] couldn't record {len(saved)} change(s) saved on this board ({e}) — "
                  "they stay pending, and the next Push saves them again")
            saved = []
    for key in plan["dropped"]:
        if data.override_identity(overrides[key]) is None:
            print(f"[sync] dropped a pending {data.override_status(overrides[key])} for #{key}: "
                  "no row has that number")
    finished = saved + plan["dropped"]
    if finished:
        data.clear_status_overrides({k: overrides[k] for k in finished})

    # Dispatch edit-tracker with only the resolved overrides — avoids GitHub's
    # workflow_dispatch input size limit that the full base64 tracker can exceed.
    # Nothing resolved → nothing to push (don't fire an empty workflow run).
    cloud_payload = plan["payload"]
    if cloud_payload:
        try:
            gh.trigger_workflow(EDIT_WORKFLOW, {"status_overrides_json": json.dumps(cloud_payload)})
        except gh.GhError as e:
            detail = str(e)
            if saved:
                one = len(saved) == 1
                detail += (f" — {len(saved)} change{'' if one else 's'} to roles the cloud "
                           f"doesn't have yet {'was' if one else 'were'} saved on this board.")
            raise SyncError(502, detail) from e
        # Clear the keys we pushed (re-reading under the lock, and only while
        # each still holds the value read here), leaving the genuinely-pending
        # unresolved ones and anything recorded or rewritten during the gh
        # round-trip.
        data.clear_status_overrides({k: overrides[k] for k in plan["dispatched"]})
        # Persist dispatched overrides so they survive Refresh and restarts until
        # the pipeline produces a new artifact that already has the correct statuses.
        with data.editing_overrides(PUSHED_OVERRIDES_FILE) as pushed:
            # A status, or {status, note} for a by-hand mark the overlay must
            # keep showing until the row carries it (data.pushed_overlay_value).
            pushed.update({num: data.pushed_overlay_value(v) for num, v in cloud_payload.items()})
    # `unresolved` matched no row the board can tell is theirs; `save_failed`
    # did, and could not be written (a file another program holds open) —
    # told apart because the person's remedy differs.
    return {"pushed": len(cloud_payload), "saved_locally": len(saved),
            "unresolved": len(plan["unresolved"]),
            "save_failed": len(plan["local"]) - len(saved), "base": base_source,
            **({"warning": pulled["warning"]} if pulled.get("warning") else {})}
