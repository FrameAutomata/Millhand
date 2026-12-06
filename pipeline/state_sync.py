"""Push and Refresh: where local tracker state meets the cloud's.

Refresh pulls the daily's newest `pipeline-output-*` artifact and merges it
into the local career-ops (cloud wins for shared rows; local-only rows are
kept), then fills in the report files the cloud's rows link and this install
does not have from the newest Export Reports run (backfill_reports). Push
sends the pending status overrides — kanban drags, the re-check's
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
import re
import shutil
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from pipeline._batch_common import (
    RESERVED_REPORT_SUFFIX,
    _company_slug,
    _report_int,
    _report_num_prefix,
    acquire_process_lock,
    atomic_write_text,
    release_process_lock,
    report_numbers_on_disk,
    resolve_report,
)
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

# Export Reports: dispatched by hand, it restores the state cache and uploads the
# WHOLE report history (plus the tracker) as `reports-export-<run id>`. The daily
# artifact carries only the reports its own run minted (#129), so an install that
# started pulling mid-history — a board attached to a copy months old, a new
# machine — has every tracker row and few of the reports behind them. Refresh
# applies the newest export to fill those in (backfill_reports). It never
# DISPATCHES one: that spends the account's Actions minutes, and is the
# operator's call. The retention is the export upload's `retention-days`: an
# export run older than that has no artifact left, and downloading one anyway
# would fail on every Refresh. tests/test_state_sync.py holds all three to the
# workflow.
EXPORT_WORKFLOW = "export-reports.yml"
EXPORT_ARTIFACT_PATTERN = "reports-export-*"
EXPORT_RETENTION_DAYS = 7

# Where an export is downloaded: a scratch dir of its own, since gh wipes the
# dir it downloads into, and removed again once the reports are copied out —
# it is a second copy of the whole history. Isolated for every test by conftest,
# as UI_CACHE is.
REPORT_EXPORT_CACHE = ROOT / ".ui-cache" / "report-export"

# {"run_id": N}: the export run this install last applied, so an hourly Refresh
# with reports still missing — ones the export did not have either — does not
# download the same export again every hour.
REPORT_EXPORT_FILE = ROOT / ".ui-cache" / "report-export.json"

# What the report pane says for a report the cloud's tracker links and this
# install does not have yet (cloud_links_report): a row whose report is simply
# still in the cloud, rather than a report that is lost.
REPORT_NOT_HERE_YET = ("The report for this role hasn't reached this board yet. "
                       "It arrives when this copy's Export Reports runs.")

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
# pid as reclaimable) and the lock file the rest; MAX_AGE outlasts a Refresh's
# gh timeouts — a run list (120 s) and a download (300 s) for the pull, and
# the same again for the report export it may then apply — so only a hung
# holder is ever reclaimed.
SYNC_LOCK_FILE = ROOT / ".ui-cache" / "sync.lock"
_SYNC_LOCK_MAX_AGE = 1200.0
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


# ── Report backfill (Export Reports) ─────────────────────────────────────────

# A name the backfill may give a file in reports/: `NNN-<slug>.md`, one plain
# component — no separator, no `:` (on Windows `042-a:b.md` writes a stream of
# a file `042-a`), no control character. Checked on the export's own file name,
# since that is the name written; a reservation lock is refused beside it.
_PLAIN_REPORT_NAME_RE = re.compile(r"^\d+-[^/\\:\x00-\x1f]+\.md$")
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _missing_reports(career_ops: Path, cloud_md: str) -> list[dict]:
    """The rows of the cloud tracker whose report is not on this install: they
    have a Report link (a row with none is not missing), and neither the file
    the link names nor a report with its number (find_report_file's rule, which
    is how the report pane looks one up) is on disk.

    The cloud's rows rather than the whole local tracker: reconcile_trackers
    keeps them verbatim there, and every other local row is local-only —
    evaluated on this install, so its report was written here and no export
    holds it. Asking only the cloud's rows is also what keeps an export file off
    a local-only row's report number. The renumbering nearly does that alone:
    reconcile_trackers moves every local-only row off each number the merged
    cloud tracker claims (each cloud row's `[N]`), so no cloud row's number is
    a local-only row's, and since `_export_file` copies only a file numbered as
    its cloud row's `[N]`, a report copied for a cloud row cannot become a
    second file under one. What
    it cannot see is a number the cloud has minted since the daily this Refresh
    merged, which an export dispatched after that daily can hold — and which a
    local-only row whose own report was deleted here may also carry. Asked
    about, that row would be given the cloud's report; not asked, it never is."""
    if not cloud_md.strip():
        return []
    on_disk = report_numbers_on_disk(career_ops / "reports")
    missing, seen = [], set()
    for row in data.parse_applications_text(cloud_md):
        num, path = row.get("report_num", ""), row.get("report_path", "")
        if not (num or path) or (num, path) in seen:
            continue
        seen.add((num, path))
        if _report_int(num) in on_disk or (path and (career_ops / path).is_file()):
            continue
        missing.append(row)
    return missing


def _export_file(export: Path, row: dict) -> tuple[Path | None, str]:
    """The export's report for a row missing its own, as (file, "") — or
    (None, "") when the export does not have it, or (None, why) when what it
    has is not something to copy.

    Resolved by the readers' own rule (resolve_report: the file the link names,
    else the one report with the row's number, the company telling two apart),
    so a link whose slug the model invented (#162), naming a file that never
    existed under any name, still finds the report the board looks up by
    number. Only a plain `reports/<name>` link is looked up, so nothing in a
    tracker cell can point the lookup outside the export's reports/; and the
    answer must be a regular file directly in it, with a plain report name —
    never a symlink, a directory or a lock — since that name is the one this
    install's reports/ gets.

    Two more rules, because a copy is permanent (its number is then on disk,
    so the row stops counting as missing, and `_copy_new` never replaces it)
    and the wrong report is worse than none: the report pane, cover letters
    and both tailors would all take it as the row's own. The file must be
    numbered as the row's `[N]` — what the pane looks it up by, and the number
    reconcile_trackers keeps every local-only row off; an older or hand-edited
    `[002](reports/005-a.md)` would otherwise put the cloud's report under a
    local-only row's 005. And a file found by number rather than by the
    link's own name must name the row's company and date (`_names_the_row`):
    resolve_report takes a lone file with the number whoever it belongs to,
    which is safe within one numbering history and wrong across a start-over
    that cleared the cloud, where numbering restarts at 001 while an export
    from before it still holds the old 001."""
    link = PurePosixPath(row.get("report_path", ""))
    if len(link.parts) != 2 or link.parts[0] != "reports" or "\\" in link.name:
        return None, f"link {row.get('report_path', '')!r} is not reports/<file>"
    src = resolve_report(export, f"reports/{link.name}", num_text=row.get("report_num", ""),
                         company=row.get("company", ""))
    if src is None:
        return None, ""
    if (src.parent != export / "reports" or src.is_symlink() or not src.is_file()
            or not _PLAIN_REPORT_NAME_RE.match(src.name)
            or src.name.endswith(RESERVED_REPORT_SUFFIX)):
        return None, f"{src.name!r} is not a plain report file"
    wanted = _report_int(row.get("report_num"))
    if wanted is None or _report_int(_report_num_prefix(src.name)) != wanted:
        return None, f"{src.name!r} is not numbered as the row's [{row.get('report_num', '')}]"
    if src.name != link.name and not _names_the_row(src.name, row):
        return None, (f"{src.name!r} has {row.get('company', '')!r}'s report number "
                      "but not its company and date")
    return src, ""


def _names_the_row(name: str, row: dict) -> bool:
    """Whether a report filename is plausibly this row's own evaluation:
    write_job_result names a report `{num}-{company-slug}-{date}.md`, so the
    row's company slug as a whole hyphenated run and the row's date at the end
    (merge-tracker writes a re-evaluation's date through with its report
    link). Hyphen-bounded, so "Co" does not match `001-oldco-…`. A row whose
    company or date cannot be read, a company spelling the row kept on a
    fuzzy fold, or a file named any other way is not a match: the row stays
    missing, which is the safe direction."""
    slug = _company_slug(row.get("company", ""))
    date = (row.get("date") or "").strip()
    return bool(slug and _ISO_DATE_RE.fullmatch(date)
                and f"-{slug}-" in name and name.endswith(f"-{date}.md"))


def _copy_new(src: Path, dest: Path) -> bool:
    """Copy `src` to `dest` only if nothing is there — an exclusive create, so
    an existing file (or a link, or one written meanwhile) is never replaced.
    False when something was. A copy that fails part-way removes what it
    wrote, so a short file never reads as the report."""
    try:
        out = open(dest, "xb")
    except FileExistsError:
        return False
    try:
        with out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return True


def _applied_export() -> str:
    """The run id of the export this install last applied, "" when none."""
    try:
        return str(json.loads(REPORT_EXPORT_FILE.read_text(encoding="utf-8")).get("run_id", ""))
    except (OSError, ValueError, AttributeError):
        return ""


def _export_expired(run: dict) -> bool:
    """Whether `run` is older than its artifact's retention, so the artifact is
    gone. A createdAt that cannot be read is not judged: the download says."""
    try:
        when = datetime.fromisoformat(str(run.get("createdAt") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - when > timedelta(days=EXPORT_RETENTION_DAYS)


def _apply_newest_export(career_ops: Path, missing: list[dict]) -> tuple[int, str]:
    """Download the newest Export Reports run and copy out the missing rows'
    reports. Returns (copied, warning). Raises gh.GhError, or whatever else
    the download or the copy does; the caller turns any of it into a line."""
    n = len(missing)
    some = f"{n} report{'' if n == 1 else 's'} the tracker links {'is' if n == 1 else 'are'} not here"
    run = gh.latest_successful_run([EXPORT_WORKFLOW])
    if run is None:
        print(f"[sync] {some}, and this copy has no Export Reports run to fill them in from.")
        return 0, ""
    run_id = run["databaseId"]
    if str(run_id) == _applied_export():
        print(f"[sync] {some}, and Export Reports run #{run_id}, already applied, "
              "did not have them.")
        return 0, ""
    if _export_expired(run):
        print(f"[sync] {some}; the newest Export Reports run (#{run_id}) is older than its "
              f"{EXPORT_RETENTION_DAYS}-day artifact. Run Export Reports again to fill them in.")
        return 0, ""
    # Emptied raising, as _pull empties UI_CACHE: gh.download_artifact ignores
    # the errors of its own wipe, and a file that survived it would fail every
    # download as "file exists" without saying why.
    if REPORT_EXPORT_CACHE.exists():
        shutil.rmtree(REPORT_EXPORT_CACHE)
    export = gh.download_artifact(run_id, REPORT_EXPORT_CACHE, EXPORT_ARTIFACT_PATTERN)
    local = career_ops / "reports"
    copied, odd, failed = 0, [], []
    # A folder that is a link would pass every check below on files that live
    # somewhere else: the files are checked one by one, the folders here. Not
    # retried — another download of this run brings the same folder.
    if export.is_symlink() or (export / "reports").is_symlink():
        print(f"[sync] copied nothing from Export Reports run #{run_id}: its reports/ "
              "is a link, not a folder.")
        missing = []
    # The export's tracker is never read, let alone copied: the board's tracker
    # comes from the daily's artifact, through the merge that keeps local-only
    # rows and pending statuses.
    for row in missing:
        src, why = _export_file(export, row)
        if why:
            odd.append(why)
        if src is None:
            continue
        try:
            local.mkdir(parents=True, exist_ok=True)
            copied += _copy_new(src, local / src.name)
        except OSError as e:
            failed.append(f"{src.name}: {e}")
    if copied:
        print(f"[sync] added {copied} report{'' if copied == 1 else 's'} from "
              f"Export Reports run #{run_id}.")
    if odd:
        print(f"[sync] left {len(odd)} missing report{'' if len(odd) == 1 else 's'} out of "
              f"Export Reports run #{run_id}: " + "; ".join(odd[:5])
              + ("; …" if len(odd) > 5 else ""))
    if failed:
        # Not recorded as applied, so the next Refresh copies what is still missing.
        return copied, (f"Couldn't copy {len(failed)} report{'' if len(failed) == 1 else 's'} "
                        f"from this copy's report export ({failed[0]}); the next Refresh "
                        "tries again.")
    try:
        atomic_write_text(REPORT_EXPORT_FILE, json.dumps({"run_id": run_id}))
    except OSError as e:
        print(f"[sync] couldn't record Export Reports run #{run_id} as applied ({e}) — the "
              "next Refresh downloads it again.")
    return copied, ""


def backfill_reports(career_ops: Path, cloud_md: str) -> dict:
    """Fill in, from the newest Export Reports run, the report files the cloud
    tracker's rows link and this install does not have (`_missing_reports`):
    only those files, each under the name the export has it by, never over an
    existing one, and never the tracker. Returns {"backfilled": N}, with
    `missing` — how many of those reports are still not here — when any are,
    and `warning` when the export could not be applied.

    Best-effort, and never raises: it runs after Refresh's merge has written,
    so a gh error or a bad artifact is one line and a field in the result, not
    a failed Refresh. With nothing missing it makes no gh call at all — the
    hourly Refresh asks GitHub nothing more than it did. An export run is
    applied once (REPORT_EXPORT_FILE), and one whose artifact has expired is
    never downloaded; an export that could not be downloaded is not recorded,
    so the next Refresh tries it again."""
    copied, missing, warning = 0, [], ""
    try:
        missing = _missing_reports(career_ops, cloud_md)
        if not missing:
            return {"backfilled": 0}
        copied, warning = _apply_newest_export(career_ops, missing)
        if copied:
            missing = _missing_reports(career_ops, cloud_md)
    except Exception as e:  # noqa: BLE001 — never the reason a merged Refresh fails
        warning = (f"Couldn't bring in this copy's report export ({e}); the next Refresh "
                   "tries again.")
    finally:
        shutil.rmtree(REPORT_EXPORT_CACHE, ignore_errors=True)
    if warning:
        print(f"[sync] {warning}")
    return {"backfilled": copied, **({"missing": len(missing)} if missing else {}),
            **({"warning": warning} if warning else {})}


def cloud_links_report(report_num: str) -> bool:
    """Whether the cloud tracker this install last pulled links a report with
    this number: a report missing here that is still in the cloud, which an
    Export Reports run brings (backfill_reports), rather than one that is lost.
    False with no pulled tracker — a local install that never Refreshed — which
    keeps that install's report pane as it was."""
    wanted = _report_int(report_num)
    if wanted is None:
        return False
    try:
        text = CLOUD_TRACKER_FILE.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False
    return any(_report_int(row.get("report_num")) == wanted
               for row in data.parse_applications_text(text))


def refresh(career_ops: Path) -> dict:
    """Merge the newest successful pipeline artifact into `career_ops`
    (offline-first: the merged tracker lives durably in local, so it survives
    restarts and offline periods). A gh/credits error leaves local intact.
    Then fill in the reports the cloud's rows link and this install lacks from
    the newest Export Reports run (backfill_reports), which never fails it."""
    with one_sync_at_a_time():
        try:
            run = gh.latest_successful_run(PIPELINE_WORKFLOWS)
            if run is None:
                raise SyncError(404, "No successful pipeline runs found yet.")
            summary = _pull(run, career_ops)
        except gh.GhError as e:
            # Offline / no credits: keep the last-synced local tracker untouched.
            raise SyncError(502, f"{e} — showing last-synced local data.") from e
        # Under the lock: it writes reports/, as every pull does. Here and not
        # in _pull, which Push runs too, and a Push is for statuses: it should
        # not wait on a download of the whole report history. The cloud rows
        # are the ones this pull merged, or, from an artifact with no tracker
        # (whose merge was skipped), the ones the last pull did.
        cloud_md = summary["cloud_md"]
        if not cloud_md.strip():
            try:
                cloud_md = CLOUD_TRACKER_FILE.read_text(encoding="utf-8")
            except (OSError, ValueError):
                cloud_md = ""
        backfill = backfill_reports(career_ops, cloud_md)
    return {
        "run_id": run["databaseId"],
        "created_at": run.get("createdAt"),
        "title": run.get("displayTitle"),
        "rows": summary["rows"],
        "renamed_reports": len(summary["renames"]),
        "kept_statuses": summary["carried"],
        "requeued": summary["requeued"],
        # Reports copied in from Export Reports; how many the cloud's rows link
        # that are still not here; why the export could not be applied. The
        # page says only the first: a person on a board cannot dispatch an
        # export or mend a download, and the report pane says why a report is
        # missing where they look for it.
        "backfilled": backfill["backfilled"],
        **({"missing_reports": backfill["missing"]} if backfill.get("missing") else {}),
        **({"backfill_warning": backfill["warning"]} if backfill.get("warning") else {}),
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
