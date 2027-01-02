"""Read-side data access for the local UI.

Parses career-ops/data/applications.md (the tracker) into structured rows and
renders individual report markdown files to HTML. Pure functions, no FastAPI
import — so they're unit-testable without standing up a server.
"""

import contextlib
import functools
import json
import re
import shutil
import threading
import time
from datetime import date
from pathlib import Path

from pipeline._batch_common import (
    _NOTES_URL_RE,
    _REPORT_LINK_RE,
    _addition_lines,
    _first_url,
    _newest_wins,
    _report_int,
    _report_link,
    ADDITION_COLUMNS,
    BY_HAND_RE,
    LIVENESS_CLOSED_RE,
    REOPENED_RE,
    acquire_process_lock,
    atomic_write_text,
    by_hand_mark,
    closed_by_recheck,
    find_report_file,
    compose_notes,
    has_notes_url,
    headed_addition_row,
    read_addition,
    identity_key,
    notes_urls,
    read_url_set,
    recheck_discarded,
    release_process_lock,
    score_value,
    skip_decided,
    tracker_req_id,
)
from pipeline import countries, never_apply, tracker_layout
# Standard library only at import time (its fetches import `requests` inside
# the call), so this module still imports in the daily digest's UI-free venv.
from pipeline.screen import board_posting_key, posting_key
from pipeline.work_location import (
    REEVAL_MARK_RE, area_verdict, commutable_area, work_location_from_notes,
)
from pipeline.tracker_layout import (
    CANONICAL_COLUMNS,
    SEPARATOR_RE as _SEPARATOR_RE,
    is_score_cell,
    header_columns as _header_columns,
)

# The UI's pending-status-changes channel: {row key: status-or-record}. Kanban
# drags and the apply stage's auto-submits both write here; /api/jobs overlays
# it onto the rows and the Push button sends it to the cloud tracker. Defined
# once — both server.py and the apply stage go through the accessors below
# rather than re-deriving the path or re-implementing read/modify/write.
#
# A value is a record {"status", "company", "role"[, "url"][, "req"][, "note"]}
# keyed by the row number it was recorded against — the number is a slot and
# the identity (with the row's posting URL and req id, which tell apart two
# reqs sharing it) is what the consumers place it by (`row_locator`), because
# a Refresh renumbers every row the cloud tracker lacks. A plain status string
# is the older shape (a drag before drags carried their row's identity, or a
# caller with no row in hand); it means the row at its key, and a pull stamps
# it with that row's identity before it can renumber (`stamp_bare_overrides`).
# See override_status/override_identity/override_url/override_req.
STATUS_OVERRIDES_FILE = (
    Path(__file__).resolve().parent.parent.parent / ".ui-cache" / "status-overrides.json"
)

# One in-process lock around every read/modify/write of the override file, so
# concurrent server requests (a kanban drag + a push) can't lose each other's
# update. Cross-process torn reads are handled separately by atomic_write_text
# (a reader sees either the whole old file or the whole new one, never a
# half-written one that would parse as {} and wipe the user's pending triage).
_status_lock = threading.Lock()

# The thread lock serializes THREADS, and the override files have writers in
# more than one process: the UI, the orchestrate subprocess a local run starts
# (the re-check's Discards, handoff's outcomes and the merge's reopens all go
# through record_status_changes), and a Push from outside the UI once
# pipeline/state_sync.py has a second caller (#211). So every read/modify/write
# also holds a pid lock file beside the file it edits — both locks, never the
# file alone: acquire_process_lock treats its own pid as reclaimable, so two
# threads of one process would each "take" it. An edit lasts milliseconds, so a
# holder older than MAX_AGE is hung and reclaimed, and WAIT outlasts MAX_AGE so
# even that is waited out. Past WAIT the edit goes ahead unlocked with a
# warning, which is how it ran before the lock existed: every caller is
# best-effort, and refusing would drop a person's drag on the floor.
_OVERRIDE_LOCK_MAX_AGE = 10.0
_OVERRIDE_LOCK_WAIT = 15.0


def override_lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


def _try_override_lock(lock: Path) -> bool:
    """One attempt at `lock`. An OSError is a miss rather than a raise — a
    Windows sharing violation on a lock file mid-delete, or a directory that
    cannot be written — so the caller keeps waiting and then goes ahead
    unlocked, as documented above, instead of dropping the edit."""
    try:
        return acquire_process_lock(lock, max_age=_OVERRIDE_LOCK_MAX_AGE)
    except OSError:
        return False


@contextlib.contextmanager
def override_file_lock(path: Path):
    """Hold the thread lock and `path`'s cross-process lock for one
    read/modify/write of `path`. Not re-entrant — never nest two."""
    lock = override_lock_path(path)
    with _status_lock:
        deadline = time.monotonic() + _OVERRIDE_LOCK_WAIT
        while not (held := _try_override_lock(lock)) and time.monotonic() < deadline:
            time.sleep(0.02)
        if not held:
            print(f"[status] {lock.name} still held by another process after "
                  f"{_OVERRIDE_LOCK_WAIT:.0f}s — editing {path.name} without it")
        try:
            yield
        finally:
            if held:
                release_process_lock(lock)


@contextlib.contextmanager
def editing_overrides(path: Path | None = None, *, strict: bool = False):
    """One read-modify-write of an override map, under override_file_lock: the
    one shape every writer of either override file goes through, so "every
    edit takes the lock" holds by construction rather than by each site
    remembering. A raise inside the block skips the save. The save is
    best-effort like every caller; `strict` raises its OSError instead, for the
    one writer that must not carry on as if it had saved (a pull, whose merge
    would then overwrite the only other copy of what it was saving)."""
    p = path or STATUS_OVERRIDES_FILE
    with override_file_lock(p):
        overrides = load_status_overrides(p)
        yield overrides
        if strict:
            atomic_write_text(p, json.dumps(overrides, indent=2))
        else:
            save_status_overrides(overrides, p)


def load_status_overrides(path: Path | None = None) -> dict:
    """Read the override map. Tolerates a missing/corrupt file (returns {}),
    and guards against a non-dict top-level so a malformed file can't poison
    callers that index it."""
    p = path or STATUS_OVERRIDES_FILE
    try:
        overrides = json.loads(p.read_text(encoding="utf-8"))
        return overrides if isinstance(overrides, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_status_overrides(overrides: dict, path: Path | None = None) -> None:
    """Atomically persist the override map. Best-effort on OSError."""
    p = path or STATUS_OVERRIDES_FILE
    try:
        atomic_write_text(p, json.dumps(overrides, indent=2))
    except OSError:
        pass


def override_status(value) -> str:
    """The status string from an override value, whichever shape it is."""
    if isinstance(value, dict):
        return str(value.get("status", ""))
    return str(value)


def override_identity(value) -> tuple[str, str] | None:
    """The (company, role) identity anchor from an override value, or None for
    a plain-string (num-keyed) override."""
    if isinstance(value, dict):
        company = (value.get("company") or "").strip()
        role = (value.get("role") or "").strip()
        if company or role:
            return company, role
    return None


def override_note(value) -> str:
    """The Notes text an override carries — the re-check's Closed mark or the
    merge's Reopened mark (#163) — or "" for one that carries none."""
    if isinstance(value, dict):
        return str(value.get("note") or "")
    return ""


def clear_status_overrides(snapshot: dict, path: Path | None = None) -> None:
    """Remove the overrides a push dispatched: `snapshot` is {key: the value it
    pushed}. Re-reads under the lock and removes a key ONLY while it still holds
    that value, so anything written between the push's snapshot and now
    survives — a new key (an apply auto-submit) and equally a pushed key
    rewritten meanwhile (a card dragged again during the gh round-trip), whose
    newer value the cloud has not seen. A blanket overwrite-with-{} or a
    key-only pop would silently drop either."""
    p = path or STATUS_OVERRIDES_FILE
    try:
        with editing_overrides(p) as overrides:
            for k, v in snapshot.items():
                if overrides.get(str(k)) == v:
                    del overrides[str(k)]
    except OSError:
        pass


def apply_override_note(row: dict, note: str) -> None:
    """Show a pending or pushed override's Notes mark on a row before the
    tracker carries it: the fields a mark decides are re-derived on the row's
    Notes plus that mark, the way the parser would derive them once it lands.
    Today that is the evaluator-Skip lift (#183): a by-hand status write on a
    `Decision: Skip` row records "Set <Status> … (by hand)", and until the
    artifact carries it the tag would stay on the card the person just moved."""
    if note and row.get("skip_decided"):
        row["skip_decided"] = skip_decided(f"{row.get('notes') or ''} — {note}")


def pushed_overlay_value(value):
    """What a Push sends for a change, and what the pushed overlay keeps of it:
    its status, with the Notes mark it carries, which is how the board later
    knows the change arrived (`pushed_change_landed`), and for a re-check's
    Discard the posting it is about (`closed_another_posting`). A person's
    Discard goes out with the by-hand mark whether or not the drag gave it one
    (`by_hand_note_for`): the cloud's re-check writes that status too, and may
    close the row before the Push lands, when an unmarked one read as its own
    and the job posted again came back to Evaluated."""
    status, note = override_status(value), override_note(value)
    if not note and canonical_status(status) == "Discarded":
        note = by_hand_mark(date.today().isoformat(), status)
    if not note:
        return status
    return {"status": status, "note": note,
            **({"url": override_url(value)} if _is_closure(value) and override_url(value) else {})}


def _named(sent, row: dict) -> dict:
    """A change as it is dispatched: with the company and role of the cloud row
    it is for, which `apply_cloud_overrides` checks before it writes (#303)."""
    return {**(sent if isinstance(sent, dict) else {"status": sent}),
            "company": row.get("company") or "", "role": row.get("role") or ""}


def pushed_change_landed(value, row: dict) -> bool:
    """Whether the tracker row at a pushed entry's number has taken the change,
    so the overlay is done with it: its Notes hold the mark that was sent,
    whatever its status is by now — something newer has replaced it, a merge
    that reopened the role or a re-check that closed it again, and asking for
    the status as well held the board on the older one for good (#316). An
    entry with no by-hand mark is done once the status matches too, so a mark
    that never lands in the cloud (#254) cannot hold a status on the row; one
    with it is not, since a by-hand lift of an evaluator Skip (#183) sets the
    status the row already has, and a Discard may find the re-check's there.

    A Discard kept as the bare status has no mark to finish on: an older
    version kept every one so. It is done once the role has been reopened, or
    a board that had hidden an open role that way would hide it for good."""
    note, notes = override_note(value), row.get("notes") or ""
    if note_landed(notes, note) or (value == "Discarded" and _newest_wins(
            notes, REOPENED_RE, (LIVENESS_CLOSED_RE, BY_HAND_RE))):
        return True
    return not BY_HAND_RE.search(note) and row.get("status_canonical") == override_status(value)


def _is_closure(value) -> bool:
    """Whether a change is the liveness re-check's own Discard: the note it
    carries is a Closed mark (#163)."""
    return recheck_discarded(override_status(value), override_note(value))


def closed_another_posting(value, row: dict) -> bool:
    """Whether `value` is the re-check's Discard of a posting `row` has moved
    on from. That Discard says ONE posting is gone, so it is never shown on,
    or sent for, a row whose newest evaluation read another: it hid a role
    the cloud had reopened, and the next Push Discarded it there too. A
    person's Discard is about the role, and a link missing on either side
    tells nothing."""
    about, now = _posting(override_url(value)), _posting(_row_url(row))
    return bool(about and now) and about != now and _is_closure(value)


def set_on_the_board(value) -> bool:
    """Whether a change waiting on the board puts its row at a status the
    person chose, or an agent's outcome: anything but Evaluated and the
    re-check's own Discard."""
    return canonical_status(override_status(value)) != "Evaluated" and not _is_closure(value)


def pushed_to_show(rows: list[dict], pushed: dict) -> tuple[list[tuple[dict, object]],
                                                            dict[str, object]]:
    """The pushed entries over `rows`, by row number: the (row, value) pairs
    still to be shown, and {num: value} of those the row has caught up with
    (`pushed_change_landed`). A re-check's Discard of a posting its row has
    left is neither."""
    show: list[tuple[dict, object]] = []
    caught_up: dict[str, object] = {}
    for row in rows if pushed else ():
        num = str(row.get("num"))
        if num not in pushed:
            continue
        if pushed_change_landed(pushed[num], row):
            caught_up[num] = pushed[num]
        elif not closed_another_posting(pushed[num], row):
            show.append((row, pushed[num]))
    return show, caught_up


def changes_on(rows: list[dict], pushed: dict, waiting: dict, *,
               its_posting: bool = False) -> list[tuple[dict, object]]:
    """[(row, value)]: the change not in the tracker yet that each of `rows`
    has, the waiting one before the pushed one. `its_posting` takes a waiting
    change only for a row that holds the posting it was made on — asked of the
    cloud's rows, among which a card only this board has is missing, and a
    change made on it would be placed on the cloud's card for the same title."""
    on = {id(row): (row, value) for row, value in pushed_to_show(rows, pushed)[0]}
    locate = row_locator(rows) if waiting else None
    for key, value in waiting.items():
        row = locate(key, value)
        if row is not None and (not its_posting
                                or _posting(override_url(value)) in _postings(row)):
            on[id(row)] = (row, value)
    return list(on.values())


def rows_as_shown(text: str, pushed: dict | None = None,
                  waiting: dict | None = None) -> list[dict]:
    """A tracker's rows for matching this board's cards with the cloud's, each
    told closed or not (`_closed`) the way the BOARD shows it. The files say
    neither in time: a posting the re-check here has just closed is still open
    in the cloud's results, so the card added for the job posted again was
    taken off for it, and a card the person has set to Applied, or Discarded
    for good, still reads as the re-check's Discard."""
    rows = parse_applications_text(text)
    for row, value in changes_on(rows, pushed or {}, waiting or {}, its_posting=True):
        if not closed_another_posting(value, row):
            row["closed"] = _is_closure(value)
    return rows


def note_landed(row_notes: str, note: str) -> bool:
    """Whether the tracker now carries `note`. Contained, not an exact " — "
    clause: the cloud appends the mark at the END of the cell, and
    merge-tracker joins a later re-evaluation straight onto it with ". " or
    "; " (its location rule fires on nearly every row), so the clause becomes
    "Set Evaluated … (by hand); Re-eval …" and an exact match would hold the
    entry in the pushed overlay for good. The mark carries its date, so
    containment does not match an older lift."""
    return bool(note) and note in (row_notes or "")


def override_matches_row(value, row: dict) -> bool:
    """Whether an identity-anchored override targets this tracker row (matched
    by normalized company, and role when the anchor carries one). Plain-string
    overrides are matched by num at the call site, not here."""
    identity = override_identity(value)
    if not identity:
        return False
    company, role = identity
    if identity_key(row.get("company", "")) != identity_key(company):
        return False
    want_role = identity_key(role)
    return not want_role or identity_key(row.get("role", "")) == want_role


def override_url(value) -> str:
    """The posting URL an identity-anchored override was recorded with — its
    row's `extract_url` at the time — or "" for one recorded without it."""
    if isinstance(value, dict):
        return str(value.get("url") or "").strip()
    return ""


def override_req(value) -> str:
    """The req id an identity-anchored override was recorded with — its row's
    `tracker_req_id` at the time — or "" for one recorded without it."""
    if isinstance(value, dict):
        return str(value.get("req") or "").strip().upper()
    return ""


def _row_url(row: dict) -> str:
    return extract_url(row.get("notes") or "")


def _row_req(row: dict) -> str:
    return tracker_req_id(row.get("notes") or "")


def _two_openings(url_a: str, req_a: str, url_b: str, req_b: str) -> bool:
    """Whether two records of one company::role — two rows, a row and an
    override, or two overrides — are two openings: each carries a req id and
    they disagree, merge-tracker's own proof of two openings sharing a title,
    and their posting URLs do not name one job-board posting
    (`screen.board_posting_key`: a LinkedIn job id or an Indeed job key). The
    one rule every identity check here applies a req id by (`_same_row`,
    `row_locator`, `_same_target`).

    The posting wins because the req id is read out of Notes a model wrote
    (`tracker_req_id`, merge-tracker's REQ_NUMBER_RE), where "job 2 of 3" or
    "posting 30+ days old" reads as one: two evaluations of one posting, the
    board's and the daily's, can carry two such ids by accident; read as two
    openings, the board's row was kept beside the cloud's as a second card
    for the posting, and a status set on it was never carried. The board's
    key, not the link: an Add-Job stores the link as pasted, where a trailing
    slash or a tracking parameter makes it differ from the canonical one the
    daily writes, and compared as strings the two were still two cards. And
    only a board's key: a careers page several openings of one employer
    share names no one posting, so two reqs behind it stay two, as
    merge-tracker keeps them. Only agreement counts: two postings that differ
    do not make two openings, since the other board's copy of a role is a
    posting of its own and the merge folds it on purpose (any per-posting key
    splits them). A job posted again after the re-check closed it is the
    exception, and `_posted_again` is what makes it."""
    if not (req_a and req_b) or req_a == req_b:
        return False
    board = board_posting_key(url_a)
    return not (board and board == board_posting_key(url_b))


@functools.lru_cache(maxsize=8192)
def _posting(url: str) -> str:
    """The posting a URL names (`screen.posting_key`), "" for no URL. Cached:
    every change is looked up against every row while a file lock is held."""
    return (posting_key(url) or url) if url else ""


def _postings(row: dict) -> set[str]:
    """Every posting a row's Notes name, its older evaluations' included."""
    return {_posting(u) for u in notes_urls(row.get("notes") or "")}


def _closed(row: dict) -> bool:
    """Whether a row's status is the re-check's Discard, not a person's: as the
    board shows it where the row was read that way (`rows_as_shown`), else as
    its tracker has it."""
    return row.get("closed", _closed_in_its_tracker(row))


def _closed_in_its_tracker(row: dict) -> bool:
    return (row.get("status_canonical") == "Discarded"
            and closed_by_recheck(row.get("notes") or ""))


def _posted_again(mine: dict, theirs: dict) -> bool:
    """Whether this board's row and the cloud's, one company::role, are two
    roles because the job was posted again: the re-check closed one of them,
    and the other is an evaluation of a posting that one never held (#328).

        mine              theirs closed                   theirs not closed
        closed            one                             two, unless either holds
                                                          the other's posting
        not closed        two, unless theirs holds mine   one
        no link in one    one                             one

    LOCAL row first, cloud row second, and the order matters: a cloud row that
    holds my posting is my card further on, whatever became of it since, while
    a row of mine that holds the cloud's closed posting can be that card after
    a merge here evaluated the re-post onto it, which the cloud has not seen.
    "Closed" is the re-check's Discard. A person's Discard, like any status a
    person set, is about the role, so nothing there says the job is a new one:
    the cloud's card is kept alone, and a pull says so (`cards_taken_off`)."""
    here, there = _posting(_row_url(mine)), _posting(_row_url(theirs))
    if not (here and there) or _closed(mine) == _closed(theirs):
        return False
    return here not in _postings(theirs) and not (_closed(mine) and there in _postings(mine))


def _same_row(mine: dict, theirs: dict) -> bool:
    """Whether a row of this board's tracker and one of the cloud's, in that
    order, are one role: the same company::role, not two openings by their req
    ids (`_two_openings`), and not a job closed and posted again
    (`_posted_again`, which the order is for)."""
    if _row_identity(mine) != _row_identity(theirs):
        return False
    return not (_two_openings(_row_url(mine), _row_req(mine), _row_url(theirs), _row_req(theirs))
                or _posted_again(mine, theirs))


def _by_identity(rows: list[dict]) -> dict[str, list[dict]]:
    by: dict[str, list[dict]] = {}
    for row in rows:
        by.setdefault(_row_identity(row), []).append(row)
    return by


def _in_tracker(row: dict, by_identity: dict[str, list[dict]]) -> bool:
    """Whether the cloud tracker `by_identity` indexes (`_by_identity`) has the
    role of `row`, this board's — some row of its company::role that
    `_same_row` calls the same one.
    The one test of "the cloud has this role" for the merge (which keeps a
    local row only where the answer is no) and for Push (which saves such a
    row's change on this board), so a row Push saves locally is one the next
    merge keeps, cells and all, and never one it drops."""
    return any(_same_row(row, other) for other in by_identity.get(_row_identity(row), ()))


def row_locator(rows: list[dict]):
    """The one rule for which tracker row an override targets, as a lookup over
    `rows` built once: `locate(key, value)` returns the row or None.

    An override's key is the row number it was recorded against, and that
    number is a slot, not an identity: a Refresh renumbers every row the cloud
    tracker lacks to sit after the cloud's max, so the number a drag on such a
    row was recorded under can name a brand-new cloud row an hour later — and
    the board painted the status there while Push dispatched it there. So a
    value carrying an identity is placed by it, among the rows with that
    identity — less any that is another opening than the one the value was
    recorded on (`_two_openings`: a req id that disagrees with the value's
    `req`, on a row that is not the value's `url`'s job-board posting), since
    merge-tracker keeps two rows apart on exactly that, however their titles
    read:

      - with the posting URL its row had (`url`), on the row whose posting that
        is, each link read as a posting (`screen.posting_key`, Add-Job's own
        "already on your board" test), so a link pasted with a tracking
        parameter names the row the daily wrote with the canonical one. The
        URL is the witness a renumber does not touch, and the thing
        that tells apart two reqs sharing a company::role (merge-tracker keeps
        them apart by their req ids or posting URLs: several sites of one
        hospital). The key cannot: when the cloud gains as many rows as lie
        between two such local-only rows, the second one's old number names
        the first, which has the same identity, and a status set on one req
        was shown on, and saved to, the other;
      - when no row's posting is that URL any more, on the row whose Notes
        still hold it: a re-evaluation onto a re-post keeps the old Notes
        first and the #190 backfill appends, so the posting the change was
        made on stays in its own row's cell;
      - with no URL at all (a row whose Notes hold none, an entry from before
        values carried it), on the row at its key when that row has the
        identity. The key is the only evidence left there, and it is only as
        good as the last renumber;
      - else on the one row whose req id is the value's, and failing that on
        the ONE row with the identity (the cloud's copy of the role under
        another board's URL), and on none when two have it. Among several, a
        row the re-check closed is not one a change made on another posting
        can mean, as the merge reads the two rows (`_posted_again`).

    A re-check's own Discard is placed like any other change, so that a newer
    one replaces it; whoever would show, send or save it asks first whether
    the row has left the posting it is about (`closed_another_posting`).

    A guess between two same-titled reqs puts the status on the other
    application, so none is made where a URL or a req id can tell them apart.
    A bare status still means the row at its key. Built once, so the board's
    overlay stays O(rows + overrides)."""
    by_num: dict[str, dict] = {}
    by_identity: dict[tuple[str, str], list[dict]] = {}
    by_company: dict[str, list[dict]] = {}
    url_of: dict[int, str] = {}
    posting_of: dict[int, str] = {}
    postings_in: dict[int, set[str]] = {}
    req_of: dict[int, str] = {}
    for row in rows:
        by_num.setdefault(str(row.get("num", "")).strip(), row)
        company = identity_key(row.get("company", ""))
        by_identity.setdefault((company, identity_key(row.get("role", ""))), []).append(row)
        by_company.setdefault(company, []).append(row)
        url_of[id(row)] = _row_url(row)
        posting_of[id(row)] = _posting(url_of[id(row)])
        postings_in[id(row)] = _postings(row)
        req_of[id(row)] = _row_req(row)

    def one_of(candidates, at_key):
        """The one candidate, else the one at the key among several, else None."""
        if len(candidates) == 1:
            return candidates[0]
        return at_key if any(r is at_key for r in candidates) else None

    def locate(key, value) -> dict | None:
        at_key = by_num.get(str(key).strip())
        identity = override_identity(value)
        if identity is None:
            return at_key
        company, role = (identity_key(part) for part in identity)
        # A company-only anchor matches any role, as override_matches_row reads
        # it; a blank company is an identity like any other (company "" and a
        # role), which override_matches_row matches "" to "" — so it must not
        # be refused here, or a drag on such a row can never land.
        matches = (by_identity.get((company, role), []) if role
                   else by_company.get(company, []) if company else [])
        req, url = override_req(value), override_url(value)
        matches = [r for r in matches
                   if not _two_openings(url, req, url_of[id(r)], req_of[id(r)])]
        posting = _posting(url)
        if url:
            seen = [r for r in matches if posting_of[id(r)] == posting]
            if seen:
                return one_of(seen, at_key)
            held = one_of([r for r in matches if posting in postings_in[id(r)]], at_key)
            if held is not None:
                return held
        elif at_key is not None and any(r is at_key for r in matches):
            return at_key
        if req:
            same = [r for r in matches if req_of[id(r)] == req]
            if len(same) == 1:
                return same[0]
        if url and len(matches) > 1:
            matches = [r for r in matches if not _closed(r)]
        return matches[0] if len(matches) == 1 else None

    return locate


def target_row(rows: list[dict], num, company: str | None = None,
               role: str | None = None, url: str | None = None,
               req: str | None = None) -> dict | None:
    """The row a status write from the board means: the row numbered `num`,
    checked against the company, role, posting URL and req id the board showed
    for it, when it sent them. A tab left open across a Refresh holds numbers
    the Refresh has since given to other rows, so a write by number alone lands
    on whichever row has it now; with the identity, URL and req id it lands on
    the row the person moved (`row_locator`), or on none (None — the caller
    asks them to reload) when that row is gone or is one of two nothing tells
    apart."""
    return row_locator(rows)(num, _override_value("", company, role, url=url, req=req))


def apply_pending_overlay(rows: list[dict], overrides: dict) -> None:
    """Show each pending override on the row it targets (`row_locator`), marked
    `pending`, so the board reflects edits not yet pushed across page reloads."""
    if not overrides:
        return
    locate = row_locator(rows)
    for key, value in overrides.items():
        row = locate(key, value)
        if row is None or closed_another_posting(value, row):
            continue
        status = override_status(value)
        row["status"] = status
        row["status_canonical"] = canonical_status(status)
        row["pending"] = True
        # A by-hand lift is a Notes mark (#183): show its effect now, not after
        # the next daily's artifact carries the note.
        apply_override_note(row, override_note(value))


def _same_target(existing, value) -> bool:
    """Whether two override values under one key mean the same row, judged
    without a tracker: two identities must agree, they must not be two
    openings (`_two_openings`), and two posting URLs must name one posting too
    (`screen.posting_key`: two reqs can share the identity), while a bare value
    means "the row at this key", which a write under that key means too."""
    old, new = override_identity(existing), override_identity(value)
    if old is None or new is None:
        return True
    if not _same_identity(existing, value):
        return False
    old_url, new_url = override_url(existing), override_url(value)
    if _two_openings(old_url, override_req(existing), new_url, override_req(value)):
        return False
    return not (old_url and new_url) or _posting(old_url) == _posting(new_url)


def _same_identity(a, b) -> bool:
    """Whether two override values carry one identity (normalized)."""
    old, new = override_identity(a), override_identity(b)
    return (old is not None and new is not None
            and [identity_key(p) for p in old] == [identity_key(p) for p in new])


def _put_override(overrides: dict, key: str, value, locate=None, *,
                  replace_stranded: bool = False) -> None:
    """Write `value` under `key`, keeping the map at one pending change per row.

    Keys are slots (`row_locator`), so a plain `overrides[key] = value` goes
    wrong two ways. The slot may hold another row's change — one recorded
    before a Refresh renumbered its row — and overwriting it loses that change
    without a word, so it is moved to a free slot instead, where it is still
    placed by its identity; a bare one is given its row's identity first,
    since "the row at this key" names nothing once it has left the key. And
    another slot may hold an older change to the SAME row, which would then
    apply in whatever order the map is walked; given a locator over the
    tracker the caller read, that entry is superseded by this newer one and
    dropped. Of two changes a pull leaves for one row the later in the map
    wins, so this one is written last.

    `replace_stranded` is for a person's own write (`record_row_status`): it
    also drops every change with this one's identity that the tracker can
    place on no row — two rows share the company::role and neither a posting
    URL nor a req id says which it was set on, or the req it was set on is
    gone from the tracker (`row_locator`). Nothing can show, push or clear
    such an entry, so it would sit in the map for good (under `key~1`, when
    it held this slot), counted as pending on every Push; the person setting
    a row with that identity again is the only word on it there will be."""
    key = str(key)
    target = locate(key, value) if locate is not None else None
    if target is not None:
        for k in [k for k, v in overrides.items()
                  if (placed := locate(k, v)) is target
                  or (replace_stranded and placed is None and _same_identity(v, value))]:
            del overrides[k]
    existing = overrides.get(key)
    held = locate(key, existing) if existing is not None and locate is not None else None
    if existing is not None and (not _same_target(existing, value) or held is not None):
        if held is not None and override_identity(existing) is None:
            existing = _row_value(override_status(existing), held, override_note(existing) or None)
        n = 1
        while f"{key}~{n}" in overrides:
            n += 1
        overrides[f"{key}~{n}"] = existing
    overrides.pop(key, None)
    overrides[key] = value


def _override_value(status: str, company: str | None, role: str | None,
                    note: str | None = None, *, url: str | None = None,
                    req: str | None = None):
    """An override-map value: a bare status string, or a {status, company, role}
    record carrying an identity anchor when company/role are known — so consumers
    re-resolve the right row even if the num differs across trackers — and,
    with it, the posting URL and req id its row had (`url`, `req`), which tell
    apart two reqs sharing the identity (`row_locator`). A `note` rides in the
    record when the change carries a Notes mark (#163): the status alone
    reached the cloud, so a re-check Discard minted locally arrived there as a
    person's — which the cloud never reopens — and the next Refresh (cloud
    wins verbatim) erased the mark here as well."""
    if company or role or note:
        value = {"status": status, "company": company or "", "role": role or ""}
        if url and (company or role):
            value["url"] = url
        if req and (company or role):
            value["req"] = req.strip().upper()
        if note:
            value["note"] = note
        return value
    return status


def _row_value(status: str, row: dict, note: str | None = None):
    """An override value for `row`: its company, role, posting URL and req id,
    the anchor `row_locator` places it by wherever a Refresh renumbers the row."""
    return _override_value(status, row.get("company"), row.get("role"), note,
                           url=_row_url(row), req=_row_req(row))


def record_status_override(num: str, status: str, path: Path | None = None,
                           *, company: str | None = None, role: str | None = None,
                           note: str | None = None) -> None:
    """Record a pending status change in the UI's override file — the same
    channel a kanban drag uses. Best-effort: a failure here must never break
    the caller (the tracker-file write is the primary record).

    Pass company/role when the num's tracker identity is uncertain (the apply
    stage, whose num comes from a refreshed-or-local tracker that may use
    different numbering than the one this override is later applied against):
    the value then carries an identity anchor so consumers mark the RIGHT row,
    not whichever row coincidentally shares the num. `note` is a Notes mark to
    append with the status (`by_hand_note_for`); Push carries it along."""
    p = path or STATUS_OVERRIDES_FILE
    try:
        with editing_overrides(p) as overrides:
            _put_override(overrides, str(num), _override_value(status, company, role, note))
    except OSError:
        pass


def record_row_status(rows: list[dict], row: dict, status: str, *, note: str | None = None,
                      path: Path | None = None) -> None:
    """Record a person's status change to `row`, one of `rows` — the tracker the
    board was showing — as a pending override carrying the row's identity and
    posting URL, so it follows the row through the renumbering a Refresh does
    to rows the cloud lacks (`row_locator`); an older pending change to the
    same row is replaced rather than left to race it, and so is one with the
    row's identity that no row can be told to be (`_put_override`).
    Best-effort, as record_status_override."""
    value = _row_value(status, row, note)
    try:
        with editing_overrides(path) as overrides:
            _put_override(overrides, str(row.get("num", "")), value, row_locator(rows),
                          replace_stranded=True)
    except OSError:
        pass


def by_hand_note_for(row_notes: str, status: str, today: str | None = None) -> str:
    """The Notes mark a person's status write must carry, or "" when none is
    needed. A person's write leaves no mark of its own, so on a row whose newest
    mark is the re-check's Closed one a later Discard by hand still read as the
    re-check's (#163): bridge let a re-post of the role through and the merge
    bounced the person's Discard back to Evaluated, and nothing could confirm a
    re-check Discard as final. Only such a row gets the mark — re-selecting
    Discarded on it IS the confirmation — and an ordinary drag stays unmarked,
    so Notes do not grow a clause per drag.

    A row the evaluator decided to Skip (#183) is the same case from the other
    side: `skip_decided` keeps it out of the work-order and the selector until
    something newer than the model's verdict says otherwise, and a person
    setting its status by hand is that — the mark is what lets the next read
    see the person rather than the model."""
    if not (closed_by_recheck(row_notes) or skip_decided(row_notes)):
        return ""
    return by_hand_mark(today or date.today().isoformat(), status)


def record_status_changes(applications_md: Path, changes, *, notes: dict | None = None) -> None:
    """Batch dual-write: apply many (num, status, company, role) edits with a
    SINGLE read-modify-write of the tracker file and a SINGLE overrides-file
    update. The liveness re-check uses this to Discard many roles at once;
    record_status_change is the one-row case. Entries with an empty num are
    skipped; an all-empty/empty list is a no-op. `notes` ({num: text}) appends
    text to those rows' Notes cells in the same write — how the re-check marks
    its Discards as its own, and the merge marks the rows it reopens (#163).

    Writes BOTH places that matter:
      1. The tracker file's Status cells (minimal in-place edits), so the file
         on disk / a local run reflects them.
      2. The UI's identity-anchored override channel, so the UI shows them
         immediately and the Push button carries them to the cloud tracker.

    The override carries company/role, not just num: the num came from whatever
    tracker the caller read (a refreshed cloud artifact, or the local copy), and
    the cloud tracker mints numbers independently — anchoring on identity marks
    the row actually acted on, never a different company sharing the num. A
    change that names neither takes the identity of the row at its num in the
    tracker read here, for the same reason, and one whose identity is that
    row's takes its posting URL and req id too, which keep two same-titled
    reqs apart through a renumber (`row_locator`).

    A change with a note is the tool's own word, a re-check's Discard or a
    merge's reopening, and never replaces a waiting change that sets the row
    to a status of the person's (`set_on_the_board`). Asked under the lock, so
    a card dragged while the merge or the re-check ran counts."""
    items = [(str(n).strip(), s, c, r) for (n, s, c, r) in changes if str(n).strip()]
    notes = notes or {}
    if not items:
        return
    applications_md = Path(applications_md)
    rows: list[dict] = []
    if applications_md.exists():
        text = applications_md.read_text(encoding="utf-8")
        rows = parse_applications_text(text)
        new = text
        for num, status, _company, _role in items:
            new = _edit_row_cells(new, num, status=status, note=notes.get(num))
        if new != text:
            atomic_write_text(applications_md, new)
    locate = row_locator(rows)
    try:
        with editing_overrides() as overrides:
            for num, status, company, role in items:
                # The row at num — the one the Status edit above went by.
                row = locate(num, status)
                if row is not None and not (company or role):
                    company, role = row.get("company"), row.get("role")
                value = _override_value(status, company, role, notes.get(num))
                if row is not None and override_matches_row(value, row):
                    value = _override_value(status, company, role, notes.get(num),
                                            url=_row_url(row), req=_row_req(row))
                if row is not None and notes.get(num) and any(
                        set_on_the_board(v) and locate(k, v) is row for k, v in overrides.items()):
                    continue
                _put_override(overrides, num, value, locate if rows else None)
    except OSError:
        pass


def record_status_change(applications_md: Path, num: str, status: str, *,
                         company: str | None = None, role: str | None = None) -> None:
    """Record `status` for a single tracker row `num` (tracker cell + override).
    One-row convenience over record_status_changes; no-ops on an empty num. Used
    by the apply stage (submit -> Applied, closed posting -> Discarded)."""
    record_status_changes(applications_md, [(num, status, company, role)])


# What one Push may send, in characters as they are sent (the JSON is a string
# inside JSON, its quotes escaped). GitHub refuses a workflow's inputs past
# 65,535, and refused whole, a few hundred closures from one long re-check left
# every later Push with the same map and the same refusal.
PUSH_ROOM = 60_000


def plan_push(local_md: str, cloud_md: str, overrides: dict) -> dict:
    """Decide what Push does with each pending override, given the local tracker
    and the last-pulled CLOUD tracker. Returns:
      - payload: {cloud num: {status, company, role, note, url}} to dispatch —
        edit-tracker.yml's input, always num-keyed (`pushed_overlay_value`
        says what is in each, `_named` adds whose row it is, so the cloud can
        tell) — with `dispatched`, the keys it carries, and
        `pushed`, what the pushed overlay keeps of each: the same, or the
        status alone where the cloud row held that by-hand mark already (the
        same mark twice in a day), since finding it there then proves nothing;
      - later: keys left for the next Push, the payload being full
        (`PUSH_ROOM`);
      - local: [(key, local num, value)] for rows the cloud tracker does not
        have — written into the local tracker instead (`write_local_statuses`);
      - unresolved: keys kept for a later Push;
      - dropped: keys to clear with nothing done.

    Each override acts on the row the board shows it on: `row_locator` over the
    LOCAL tracker, the lookup the board's overlay runs, so Push cannot send a
    change anywhere but the row the person sees it on. That row is a cloud row
    when the cloud tracker has the same role at its number (`_same_row`: its
    company::role, not two openings by req id, and not a job closed and posted
    again) — a pull keeps every cloud row verbatim under the cloud's own
    number — and it is dispatched under that number, which is all
    edit-tracker.yml applies a payload by (#254). A row no cloud row is the
    same role as (`_in_tracker`) is local-only: its number is whatever the last
    Refresh renumbered it to, which in the cloud is someone else's role or no
    row at all, so it is never dispatched, by construction, and its status is
    written where it can live, the local tracker, whose local-only rows every
    Refresh keeps with their cells — the same test of "local-only" the merge applies
    (`reconcile_trackers`). That includes a second req for a title the cloud
    has, told apart by req ids that disagree — the row's and every cloud row's
    of that title, so beside a cloud row with no req id, which is most of
    them, it is the same role — while the rows do not name one job-board
    posting, as merge-tracker tells them apart: the merge keeps such a row
    beside the cloud's. And it includes a job posted again, beside the cloud's
    row for the posting the re-check closed (`_posted_again`).

    The re-check's own Discard is not sent for a cloud row on another posting
    than the one it closed (`closed_another_posting`), and is dropped once this
    board's row has moved on too — here, or by the next pull
    (`changes_left_behind`).

    A row the cloud has the same role as under another number (a role added
    here that the cloud has since picked up, or a same-titled req nothing
    tells apart from the cloud's) is kept, Discards included, and never
    dispatched: by title alone it could mark the other req. That is all this
    guarantees. The next pull keeps only the cloud's row for that role
    (`reconcile_trackers`), so the board's row goes and the change is placed
    on the cloud's — the right row when it is the cloud's copy of the role,
    and the wrong one when it is another req that nothing tells apart.

    An override naming no row: a bare one is dropped, since nothing can ever
    place it and it would otherwise sit waiting for some later row to take
    that number; a Discard is dropped as it always was — a closed role will
    not reappear, and the cloud's own daily re-check catches its own closed
    roles; any other with an identity is kept for a later Push, since its
    role may yet arrive."""
    at_local = row_locator(rows_as_shown(local_md, waiting=overrides))
    cloud_rows = rows_as_shown(cloud_md, waiting=overrides)
    cloud_at = {str(r.get("num", "")).strip(): r for r in cloud_rows}
    cloud_by = _by_identity(cloud_rows)
    plan: dict = {"payload": {}, "dispatched": [], "pushed": {}, "later": [], "local": [],
                  "unresolved": [], "dropped": []}
    room = PUSH_ROOM
    for key, value in overrides.items():
        row = at_local(key, value)
        if row is not None and closed_another_posting(value, row):
            row = None
        num = "" if row is None else str(row.get("num", "")).strip()
        shared = cloud_at.get(num) if row is not None else None
        if (shared is not None and _same_row(row, shared)
                and not closed_another_posting(value, shared)):
            sent = pushed_overlay_value(value)
            wire = _named(sent, shared)
            room -= len(json.dumps(json.dumps({num: wire})))
            if room < 0:
                plan["later"].append(key)
                continue
            plan["payload"][num], note = wire, override_note(sent)
            plan["pushed"][num] = (override_status(value) if BY_HAND_RE.search(note)
                                   and note_landed(shared.get("notes"), note) else sent)
            plan["dispatched"].append(key)
        elif row is not None and not _in_tracker(row, cloud_by):
            plan["local"].append((key, num, value))
        elif row is None and (override_identity(value) is None
                              or canonical_status(override_status(value)) == "Discarded"):
            plan["dropped"].append(key)
        else:
            plan["unresolved"].append(key)
    return plan


def write_local_statuses(applications_md: Path, edits) -> list[str]:
    """Write Push's local-only statuses — `plan_push`'s (key, num, value) —
    into the tracker's Status and Notes cells, through the row editor every
    local write uses, and return the keys now carried by the file. The tracker
    is read again here, just before the replace, and each change is placed
    again (`row_locator`); one that no longer lands on the row the plan chose
    keeps its override for the next Push, and so does everything when the
    file cannot be read or replaced. A value already in the cell counts as
    written (the handoff and the re-check write their status before they
    queue it)."""
    try:
        text = applications_md.read_text(encoding="utf-8")
    except OSError:
        return []
    locate = row_locator(parse_applications_text(text))
    new, written = text, []
    for key, num, value in edits:
        row = locate(key, value)
        if row is None or str(row.get("num", "")).strip() != num:
            continue
        new = _edit_row_cells(new, num, status=override_status(value),
                              note=override_note(value) or None)
        written.append(key)
    if new != text:
        try:
            atomic_write_text(applications_md, new)
        except OSError as e:
            print(f"[sync] couldn't save {len(written)} status change(s) into "
                  f"{applications_md.name} ({e}) — they stay pending")
            return []
    return written


def note_local_saves(path: Path, applications_md: Path, items) -> None:
    """Record Push's local saves — [(key, value)], each just written into
    `applications_md` by `write_local_statuses` — in the receipt file `path`,
    anchored to the row each landed on. Push clears those pending changes, so
    until a pull has seen the tracker carry them (`settle_local_saves`) the
    tracker cell is the only copy, and any writer that read the file before
    Push's write and replaces it after (a re-check sweep, a handoff build, a
    merge) would erase it; the receipt is what puts it back. An older receipt
    for the same row is superseded. Raises OSError when the receipt cannot be
    saved, so the caller keeps the changes pending instead."""
    rows = parse_applications_text(applications_md.read_text(encoding="utf-8"))
    locate = row_locator(rows)
    with editing_overrides(path, strict=True) as saved:
        for key, value in items:
            row = locate(key, value)
            if row is not None:
                _put_override(saved, str(row.get("num", "")).strip(),
                              _row_value(override_status(value), row,
                                         override_note(value) or None), locate)


def settle_local_saves(saved: dict, rows: list[dict]) -> list[tuple[str, dict, object]]:
    """Judge Push's local-save receipts against `rows`, the tracker as a pull
    is about to merge it, and return the ones to put back as pending changes,
    as [(key, row, value)] (`queue_carried`'s items): a receipt whose row no
    longer carries its status, or the Notes mark saved with it, was
    overwritten after Push saved it. The mark is asked about too, as the
    pushed overlay asks (`note_landed`), because a by-hand lift of an
    evaluator Skip (#183) is nothing but its mark — it keeps the status the
    row already had — so a lift erased by such a writer passed on status alone
    and the Skip came back with nothing pending. Every receipt is settled by
    the call — one whose row carries it is confirmed, and one whose row is
    gone, or a re-check's Discard whose row is on another posting by now, has
    nothing to go back on."""
    locate = row_locator(rows)
    back = []
    for key, value in saved.items():
        row = locate(key, value)
        status, note = override_status(value), override_note(value)
        if row is not None and not closed_another_posting(value, row) and (
                row.get("status_canonical") != canonical_status(status)
                or (note and not note_landed(row.get("notes"), note))):
            back.append((key, row, _row_value(status, row, note or None)))
    return back


def stamp_bare_overrides(overrides: dict, rows: list[dict]) -> list[str]:
    """Give each bare (number-only) override the identity and posting URL of
    the row at its number in `rows`, in place, and drop the ones naming no row;
    returns the dropped keys. A pull runs this against the local tracker BEFORE
    the merge renumbers it, because a bare number means "the row at this
    number" only until then. With no rows at all (no tracker yet, the board
    showing raw tracker-additions) nothing is touched: there is no row to
    judge by."""
    if not rows:
        return []
    locate = row_locator(rows)
    dropped = []
    for key, value in list(overrides.items()):
        if override_identity(value) is not None:
            continue
        row = locate(key, value)
        if row is None:
            dropped.append(key)
            del overrides[key]
        else:
            overrides[key] = _row_value(override_status(value), row, override_note(value) or None)
    return dropped


def pushed_off_their_row(pushed: dict, local_rows: list[dict],
                         cloud_rows: list[dict]) -> list[tuple[str, dict | None, object]]:
    """The pushed-overlay entries a pull must take back, as [(key, the row the
    board has been showing it on or None, a pending value for that row or
    None)]. An entry is keyed by a cloud row number, and the overlay paints it
    on whatever row has that number until that row's status matches — so an
    entry whose number now names a different row in the cloud tracker (sent by
    a Push from before local-only rows were kept out of the payload, or a
    cloud tracker evicted from the cache and started again) would sit on that
    stranger row for good. `local_rows` is the tracker before the merge: it is
    the board the entry was painted on, so its row at the key is the one the
    person has been seeing the status on, and the pending value is anchored to
    it, for Push to send wherever that row now lives. A re-check's Discard is
    let go when the row, here or in the cloud, has moved to another posting
    (`closed_another_posting`)."""
    local = {str(r.get("num", "")).strip(): r for r in local_rows}
    cloud = {str(r.get("num", "")).strip(): r for r in cloud_rows}
    off = []
    for key, value in pushed.items():
        was, now = local.get(str(key).strip()), cloud.get(str(key).strip())
        same = was is not None and now is not None and _same_row(was, now)
        if same and not closed_another_posting(value, now):
            continue
        requeue = None if was is None or same or closed_another_posting(value, was) else _row_value(
            override_status(value), was, override_note(value) or None)
        off.append((str(key), was, requeue))
    return off


def lands_on(local_rows: list[dict], cloud_rows: list[dict]):
    """`row_locator`'s lookup for the CLOUD's rows as the merge about to happen
    leaves them: None for a change whose own card stays on this board beside
    the cloud's. Asked of the cloud's rows alone, a change waiting on the card
    for the job posted again was placed on the closed one by the title, and an
    Applied this board had saved for that one was not carried."""
    on_local, on_cloud = row_locator(local_rows), row_locator(cloud_rows)
    cloud_by = _by_identity(cloud_rows)

    def locate(key, value) -> dict | None:
        mine = on_local(key, value)
        if mine is not None and not _in_tracker(mine, cloud_by):
            return None
        return on_cloud(key, value)

    return locate


def changes_left_behind(overrides: dict, local_rows: list[dict],
                        cloud_rows: list[dict], carries) -> list[str]:
    """The keys of the waiting changes a pull must drop: those that say only
    that ONE posting is closed (the re-check's Discard) or open (a merge's
    reopening, a card set back to Evaluated), when the merge about to happen
    leaves the role only the cloud's card, and that card is on another posting
    or has a status of the person's. Left to wait, one was placed on it by the
    title, and hid an open role or took an Applied back. A status the person
    set is about the job (`set_on_the_board`): it is never dropped, and lands
    on the card that is left, the newest of two.

    `carries` are the statuses this pull carries onto the cloud's cards, as
    (key, cloud row, value). One from another card of the role counts too: the
    old card set back to Evaluated is no word against the Applied on the one
    added for the job posted again, while that card itself set back is."""
    on_local, on_cloud = row_locator(local_rows), lands_on(local_rows, cloud_rows)
    cloud_by = _by_identity(cloud_rows)
    placed = {key: on_cloud(key, value) for key, value in overrides.items()}
    answered = {id(row) for key, row in placed.items() if row is not None
                and set_on_the_board(overrides[key])}
    carried = {id(row): override_status(value) for _, row, value in carries}

    def is_left(key, value) -> bool:
        if set_on_the_board(value):
            return False
        mine, theirs = on_local(key, value), placed[key]
        reopening = bool(REOPENED_RE.search(override_note(value)))
        if theirs is None:      # two of the cloud's cards have the title, and none the posting
            return reopening and mine is not None and _in_tracker(mine, cloud_by)
        if id(theirs) in answered or closed_another_posting(value, theirs):
            return True
        if mine is not None and carried.get(id(theirs), mine["status_canonical"]) != mine["status_canonical"]:
            return True
        about, now = _posting(override_url(value)), _posting(_row_url(theirs))
        return bool(about and now and mine is not None and not _is_closure(value)
                    and about not in _postings(theirs) and now not in _postings(mine)
                    and (reopening or _answered(theirs)))

    return [key for key, value in overrides.items() if is_left(key, value)]


def _answered(row: dict) -> bool:
    """Whether a row read by `rows_as_shown` is at a status the person set."""
    return not _closed(row) and (
        "closed" in row or set_by_person(row.get("status_canonical", ""), row.get("notes") or ""))


def queue_carried(overrides: dict, items, locate) -> list:
    """Queue a pull's carried changes — [(key, row, value)], each `row` one of
    the rows the `row_locator` `locate` was built over — into the pending map
    in place, skipping a row that already has a pending change (that one is the
    newer word), and return the values queued.

    "Has" is where the board would show the pending change: on that row, by
    `locate`. Judged by company::role alone, a change pending on one of two
    same-titled reqs counted as the other's, so a Push's receipt or a
    taken-back pushed entry for the other was skipped — and then settled all
    the same by the pull (`state_sync._carry_overrides`), which lost the status
    the receipt existed to put back. A carry's row is the CLOUD's, so its
    locator is the cloud tracker's; that places a change recorded on this
    board's copy of the role on the cloud's copy whatever posting URL each
    carries (`row_locator`'s last steps), which is the case the old rule was
    written for."""
    queued = []
    for key, row, value in items:
        if any(locate(k, v) is row for k, v in overrides.items()):
            continue
        _put_override(overrides, key, value, locate)
        queued.append(value)
    return queued


# What the pipeline writes on a row by itself: the evaluator's Evaluated and
# SKIP. Discarded is either — the liveness re-check's when its Closed mark is the
# newest (#163), else a person's — and every other state in the vocabulary
# reaches a row only because a person set it. SKIP counts as the pipeline's even
# when a person dragged it, since the local evaluator writes it too.
_PIPELINE_STATUSES = ("Evaluated", "SKIP")


def set_by_person(status: str, notes: str) -> bool:
    """Whether a row's status is one only a person sets — what a pull carries
    when the cloud picks up the role at a pipeline status
    (`person_status_carryovers`). A status, not a mark: a person's lift of an
    evaluator Skip (#183) leaves the row Evaluated, so a lift saved on a role
    only this board has is not carried, and when the cloud picks the role up
    with a `Decision: Skip` of its own, the cloud's row wins and the tag comes
    back until the person drags the card to Evaluated again."""
    if status == "Discarded":
        return not closed_by_recheck(notes)
    return status in canonical_states() and status not in _PIPELINE_STATUSES


def set_by_pipeline(status: str, notes: str) -> bool:
    return status in _PIPELINE_STATUSES or (status == "Discarded" and closed_by_recheck(notes))


def person_status_carryovers(local_rows: list[dict], cloud_rows: list[dict],
                             today: str | None = None,
                             previous_rows: list[dict] | None = None) -> list[tuple[dict, object]]:
    """[(cloud row, override value)] for the shared rows whose local status is a
    person's and whose cloud status is only the pipeline's — what a Refresh
    would otherwise overwrite, since the cloud wins every shared row verbatim.
    The case is a role the person set by hand while only this board had it (an
    Add-Job, a local run) that the daily has since scraped too: Applied went
    back to Evaluated and the person might apply twice. A pull queues these as
    pending overrides (identity-anchored, under the cloud row's number) before
    the merge, so the board shows them and the next Push sends them. The value
    carries the by-hand mark the cloud row needs for the status to read as a
    person's (`by_hand_note_for`). Only a local row and a cloud row that are
    each other's one match (`_same_row`, `_one_counterpart`): with two
    same-titled reqs nothing tells apart there is no telling which one was
    set, and a cloud row whose req id disagrees with the local row's is the
    OTHER req for that title, which the person never touched — unless the two
    name one job-board posting, which makes them one role whatever ids a
    model's Notes happen to yield (`_two_openings`). Req ids that do
    tell two same-titled reqs apart pair them req by req, so a status on a req
    the cloud picks up after another one is carried like any other — the merge
    keeps that req's row until the cloud has it (`reconcile_trackers`), and
    without the carry the pull that brings it would drop the row and the
    person's status with it.

    `previous_rows` is the cloud tracker the last pull brought. A local status
    it already held for the role is not this board's: the local row was
    mirroring the cloud, and the cloud has moved it since — another board on
    the same copy, a hand-run Edit Tracker — so carrying it back would undo
    that writer's change and offer it to Push as this person's. The pipeline
    never moves a row off a person's status by itself (the re-check reads only
    Evaluated rows, merge-tracker keeps an existing status), so this costs
    nothing it should carry, beyond a tracker restored or rebuilt in the
    cloud, where the cloud wins as it did before. The status of a posting
    another card here holds is no such sign: the one set on the card added for
    the job posted again is no copy of it. None — no pull on record,
    the first after an upgrade — tells nothing apart, and every such row is
    carried."""
    previous = _by_identity(previous_rows) if previous_rows is not None else None
    cloud = _by_identity(cloud_rows)
    carry = []
    for identity, locals_ in _by_identity(local_rows).items():
        for local in locals_:
            shared = _one_counterpart(local, cloud.get(identity, ()), locals_)
            if shared is None:
                continue
            status = local.get("status_canonical", "")
            if (status == shared.get("status_canonical")
                    or not set_by_pipeline(shared.get("status_canonical", ""),
                                           shared.get("notes", ""))
                    or not set_by_person(status, local.get("notes", ""))
                    or (previous is not None and any(
                        _same_row(p, shared) and p.get("status_canonical") == status
                        and any(r is local for r in _on_its_posting(p, locals_))
                        for p in previous.get(identity, ())))):
                continue
            note = by_hand_note_for(shared.get("notes", ""), status, today)
            carry.append((shared, _row_value(status, shared, note or None)))
    return carry


def _one_counterpart(row: dict, others, siblings) -> dict | None:
    """The one row of `others` (the cloud's rows with `row`'s company::role)
    that `_same_row` calls the same role as `row`, provided no other of
    `siblings` (this board's rows with it, `row` included) is the same role as
    that one too. On either side a row of the very posting comes before the
    rest, and one that held it before a merge here moved it on comes next: a
    cloud card reopened with the re-post is the same role as this board's copy
    of it and as the card added here for the re-post, and it is the second
    one's status that belongs on it. A sibling the re-check closed is no rival
    either, whichever posting the cloud's card is on: `row` was only kept
    beside it as the same job posted again. Nor is one set back to Evaluated
    since: that says nothing against the Applied on `row`, which would go with it.

    With none, for a `row` the merge takes off all the same, it is the closed
    card of a posting `row` was evaluated from before: one card until the two
    were kept apart, and the only one its status can go to without a guess.
    Else None."""
    same = [other for other in others if _same_row(row, other)]
    match = _on_its_posting(row, same)
    if len(match) == 1:
        rivals = _on_its_posting(match[0], [s for s in siblings
                                            if _same_row(s, match[0]) and not _closed(s)
                                            and not _closed_in_its_tracker(s)])
        if len(rivals) == 1 and rivals[0] is row:
            return match[0]
    before = [other for other in others if same and _closed(other)
              and _posting(_row_url(other)) in _postings(row)]
    return before[0] if len(before) == 1 else None


def _on_its_posting(row: dict, rows: list[dict]) -> list[dict]:
    """Those of `rows` whose posting is `row`'s, else those that held it
    before, else those that ever shared one with it, or all of them when none
    did."""
    posting = _posting(_row_url(row))
    return ([r for r in rows if posting and _posting(_row_url(r)) == posting]
            or [r for r in rows if posting and posting in _postings(r)]
            or [r for r in rows if _postings(row) & _postings(r)] or rows)


def apply_cloud_overrides(applications_md_text: str, overrides: dict) -> tuple[str, int]:
    """Apply a Push payload — {num: {status, company, role, note, url}}
    (`pushed_overlay_value`, `_named`), or a bare {num: status} typed into the
    workflow by hand — to the tracker text
    through the same row editor every local write uses. This is what
    edit-tracker.yml runs against the cloud's cached tracker. It replaced
    an inline copy that read fixed slots (`parts[6]` for Status: one cell off on
    a Via-layout tracker) and could only carry a status, so a Discard the local
    re-check minted arrived at the cloud as a person's (#163). A dispatch can
    wait behind a daily, so the re-check's own Discard is left out where that
    daily evaluated the job posted again (`closed_another_posting`): it closed
    an open role for good. And an entry that names a role is left out where the
    row at its number is another one: the tracker was replaced, or its numbering
    restarted, after the board sent it (#303), and the board puts such a change
    back into its waiting ones at its next pull. Returns
    (new_text, rows changed); a dispatch applied twice changes nothing twice."""
    applied = 0
    rows = {str(row.get("num", "")).strip(): row
            for row in parse_applications_text(applications_md_text)}
    for num, value in overrides.items():
        row = rows.get(str(num).strip(), {})
        if closed_another_posting(value, row):
            continue
        if row and override_identity(value) and _row_identity(value) != _row_identity(row):
            # By number alone: the run's log is on GitHub.
            print(f"[sync] left #{num} as it is: that number is another role in this tracker now")
            continue
        edited = _edit_row_cells(applications_md_text, num, status=override_status(value),
                                 note=override_note(value) or None)
        if edited != applications_md_text:
            applied += 1
            applications_md_text = edited
    return applications_md_text, applied


# Canonical applications.md statuses (mirror of career-ops templates/states.yml
# + merge-tracker.mjs). The kanban board uses these as its columns.
# "Hired" is career-ops' 9th state (terminal — "offer accepted, job landed").
# It postdates this list, and an unknown status is NOT inert: the board falls
# back to `STATES.includes(s) ? s : "Evaluated"`, so a landed job rendered in
# the Evaluated column and the report pane's dropdown pre-selected Evaluated
# for it — one save away from downgrading it.
CANONICAL_STATES = [
    "Evaluated", "Applied", "Responded", "Interview", "Offer", "Rejected",
    "Discarded", "SKIP", "Hired",
]

# Map the aliases merge-tracker accepts (Spanish defaults + variants) onto the
# canonical English states, so a card written as "Evaluada" lands in the
# "Evaluated" column. Lowercased keys. Mirrors templates/states.yml.
_STATUS_ALIASES = {
    "evaluada": "Evaluated", "evaluar": "Evaluated", "condicional": "Evaluated",
    "hold": "Evaluated", "verificar": "Evaluated",
    "degerlendirildi": "Evaluated", "değerlendirildi": "Evaluated",
    "aplicado": "Applied", "aplicada": "Applied", "enviada": "Applied", "sent": "Applied",
    "basvuruldu": "Applied", "başvuruldu": "Applied",
    "respondido": "Responded",
    "yanit verildi": "Responded", "yanıt verildi": "Responded",
    "yanit_verildi": "Responded", "yanıt_verildi": "Responded",
    "entrevista": "Interview", "mulakat": "Interview", "mülakat": "Interview",
    "oferta": "Offer", "teklif": "Offer",
    "rechazado": "Rejected", "rechazada": "Rejected", "reddedildi": "Rejected",
    "descartado": "Discarded", "descartada": "Discarded",
    "cerrada": "Discarded", "cancelada": "Discarded",
    "iptal edildi": "Discarded", "iptal_edildi": "Discarded",
    "ıptal edildi": "Discarded", "ıptal_edildi": "Discarded",
    "no aplicar": "SKIP", "no_aplicar": "SKIP", "monitor": "SKIP",
    "geo blocker": "SKIP", "geo_blocker": "SKIP",
    "uygun degil": "SKIP", "uygun değil": "SKIP",
    "uygun_degil": "SKIP", "uygun_değil": "SKIP",
    "contratado": "Hired", "contratada": "Hired",
    "accepted": "Hired", "accept": "Hired",
    "kabul edildi": "Hired", "kabul_edildi": "Hired",
    "ise alindi": "Hired", "işe alındı": "Hired", "işe alindi": "Hired",
}


# career-ops ships the status vocabulary as DATA — templates/states.yml, which
# it calls the source of truth for "career-ops (writer) and dashboard (reader)".
# Read it rather than keeping a copy: the constant above went stale the moment
# upstream added `Hired`, and an unknown status is not inert — the board falls
# back to Evaluated, so a landed job rendered in the wrong column and the report
# pane was one save away from downgrading it.
#
# The constants above are the FALLBACK, not the source. career-ops is not always
# present (`run-ui.sh --data` points the UI at an extracted artifact with no
# checkout), and pyyaml — though a core requirement — is imported lazily so a
# UI-only install missing it degrades to the baked list instead of failing to
# start.
_STATES_FILE = "templates/states.yml"


def _parse_states(text: str):
    """(labels, alias->label) from states.yml, or None to decline the file."""
    import yaml   # lazy: a UI-only install without it degrades to the fallback
    entries = (yaml.safe_load(text) or {}).get("states") or []
    labels = [str(e["label"]) for e in entries if e.get("label")]
    if not labels:
        return None
    aliases = {str(a).strip().lower(): str(e.get("label") or "")
               for e in entries for a in (e.get("aliases") or [])}
    # Union both halves. Our alias map carries merge-tracker spellings the yaml
    # does not, and our labels must survive too: `canonical_status` can return a
    # baked label through a baked alias, and every consumer that compares against
    # a literal ("Evaluated" in handoff, "Discarded" in the push) would then be
    # testing against a vocabulary `canonical_states()` no longer contains.
    return ([*labels, *(s for s in CANONICAL_STATES if s not in labels)],
            {**_STATUS_ALIASES, **aliases})


def canonical_states() -> list[str]:
    """The status vocabulary in force — career-ops' when readable, else ours."""
    return _load_states()[0]


def _load_states() -> tuple[list[str], dict]:
    """career-ops ships the status vocabulary as DATA (templates/states.yml,
    "the source of truth for career-ops (writer) and dashboard (reader)"), so
    read it. The constants above are the fallback for an absent or unreadable
    checkout — see tracker_layout.load_contract, which owns that whole policy."""
    return tracker_layout.load_contract(
        _STATES_FILE, _parse_states, (CANONICAL_STATES, _STATUS_ALIASES))


def canonical_status(raw: str, vocabulary: tuple | None = None) -> str:
    """Map a raw status string to its canonical state. Unknown values pass
    through unchanged (so we never silently drop a status we don't recognize)."""
    clean = (raw or "").replace("*", "").strip()
    lower = clean.lower()
    # `vocabulary` lets a caller walking many rows resolve the contract once
    # instead of per row — the same hoist tracker_layout.data_rows does for the
    # column layout and the alias table.
    states, aliases = vocabulary if vocabulary is not None else _load_states()
    for s in states:
        if s.lower() == lower:
            return s
    return aliases.get(lower, clean)

# Canonical applications.md column order (see career-ops AGENTS.md):
#   | # | Date | Company | Role | Score | Status | PDF | Report | Notes |
# The layout a tracker actually uses is read from its header — see
# pipeline/tracker_layout.py, which both this module and bridge.py share.
_COLUMNS = list(CANONICAL_COLUMNS)

# Tracker-additions TSV column order — from the module that WRITES that file,
# so a reader and its writer cannot disagree about the layout. Note status comes
# BEFORE score here (merge-tracker.mjs swaps them when merging into
# applications.md).
# `list(...)`, matching `_COLUMNS` above: sharing the writer's mutable
# list would let an in-place edit in either module silently redefine the
# other's layout — while `_TRACKER_TSV_COLUMNS` there was snapshotted at
# import, so the sanitizers would keep enforcing the old width.
_TRACKER_COLUMNS = list(ADDITION_COLUMNS)

# The Report cell's `[042](reports/042-acme-2026-05-27.md)` is read by
# `_report_link` / `_REPORT_LINK_RE`, imported above from `pipeline._batch_common`
# — one definition for both parsers here, the merge-time sanitizer and the
# report readers, including the `../` ascent strip merge-tracker's relativised
# links need (the rationale is written there).

# Report link cell: [num](path). Used to re-anchor columns when extra cells
# shift the layout (e.g. LLM writes "Role | Remote" and the pipe splits the cell).
_REPORT_CELL_RE = re.compile(r"^\[[\w\d]+\]\([^)]+\)$")


def _realign_cells(cells: list[str], columns: list[str]) -> list[str]:
    """Recover correct column mapping when a row has extra cells.

    The LLM occasionally appends context to a role title with a bare pipe
    (e.g. "Software Engineer | Remote"), which merge-tracker.mjs writes
    verbatim into the markdown table and the pipe is interpreted as a cell
    separator. This shifts every subsequent column right.

    Strategy: anchor on the Report link cell (always [num](path)), scan the
    middle cells for a recognisable score (X.X/5) and a recognisable status
    (canonical value lookup), then reconstruct a clean row. Defaults status to
    "Evaluated" when none of the middle cells is a canonical value — which
    happens for compound-corrupted rows that have accumulated multiple extra
    score cells from re-evaluations.

    `columns` is the table's own layout, so a tracker carrying the optional Via
    column keeps its leading identity cells intact — the head to preserve and
    the Report anchor's expected slot both come from it, not from a hardcoded
    9-column assumption."""
    # The whole method is "anchor on the Report link, rebuild around it", so a
    # layout with no Report column has nothing to anchor on. detect_columns only
    # demands num/company/role/score/status (career-ops' own required set), so
    # such a layout is reachable — bail out rather than raise and take the whole
    # parse, and with it the UI's board, down with it.
    if "report" not in columns:
        return cells
    report_idx = columns.index("report")
    head = columns.index("role") + 1      # identity cells to keep verbatim
    for i, c in enumerate(cells):
        if _REPORT_CELL_RE.match(c) and i > report_idx:
            before = cells[head:i]   # cells between role and report
            score = next((v for v in before if is_score_cell(v)), "")
            known = canonical_states()
            status = next(
                (v for v in before
                 if not is_score_cell(v)
                 and canonical_status(v) in known),
                "Evaluated",      # safe default — batch rows always start here
            )
            # Rebuild the middle from the table's OWN column names, so a layout
            # that orders or omits them differently doesn't get the canonical
            # score/status/pdf tail stamped onto it.
            recovered = {"score": score, "status": status, "pdf": "null", "report": c}
            middle = [recovered.get(k, "") for k in columns[head:report_idx + 1]]
            notes_parts = cells[i + 1:]
            return (
                cells[:head]
                + middle
                + ([" | ".join(notes_parts)] if notes_parts else [""])
            )
    return cells


def extract_url(notes: str) -> str:
    """The posting URL of a Notes cell — the first URL of its newest evaluation
    — or "" if none. Shared by the apply queue (pick a posting to apply to),
    the handoff work-order, the liveness re-check (re-fetch it) and the board's
    "Open posting" link, which gets it as the row's `posting_url` (#256).

    "Newest evaluation", not "first in the cell" (#163): when a posting dies
    and the opening is re-posted, the re-eval lands on the same row and the
    live posting's URL sits AFTER the old one under merge-tracker's Notes
    merge. The first URL sent the re-check back to the dead posting
    (re-Discarding a role the merge had just reopened) and the browser agent
    to a 404. A re-eval clause with no URL of its own — upstream elides notes
    that repeat an existing clause — falls back to the first URL, which is
    then the same one — except after a `--batch` re-eval, whose notes carry no
    URL, and after several re-evals, where an intermediate one may have moved
    the posting: there it is the oldest posting until `_batch_common.
    _backfill_report_urls` appends the one the row's report names (#190). The
    fallback is deliberately not "the newest URL in the cell"; that function's
    docstring says why. The marker is `work_location.REEVAL_MARK_RE`, the one
    spelling of it every Notes reader builds on — `skip_decided` reads the
    newest evaluation through it too."""
    notes = notes or ""
    return newest_evaluation_url(notes) or _first_url(notes)


def newest_evaluation_url(notes: str) -> str:
    """The first URL after the last Re-eval marker — anywhere in the cell when
    there is none — or "": the posting the row's newest evaluation names in
    Notes itself, before `extract_url` falls back to an older one."""
    notes = notes or ""
    return _first_url(notes, max((m.end() for m in REEVAL_MARK_RE.finditer(notes)), default=0))


# Sibling of applications.md, written by pipeline/bridge.py — the URLs that came
# from an easy_apply search pass (Indeed SmartApply / LinkedIn Easy Apply).
_EASY_APPLY_URLS_FILE = "easy-apply-urls.txt"


def load_easy_apply_urls(data_dir: Path) -> set[str]:
    """The set of easy-apply URLs recorded by the bridge stage (empty if none)."""
    return read_url_set(data_dir / _EASY_APPLY_URLS_FILE)


def parse_applications(applications_md: Path, *, commutable=None) -> list[dict]:
    """Parse applications.md into a list of row dicts.

    Each dict has the _COLUMNS keys plus a derived `report_num` and
    `report_path` extracted from the Report cell's markdown link, a
    `score_value` float (parsed from the "X.X/5" Score cell, or None), a
    `posting_url` (`extract_url` of its Notes, "" when none), an
    `easy_apply` bool (that URL is in the sibling easy-apply-urls.txt), an
    `area` string — the out-of-area label (#180) when the row's recorded work
    location is outside the candidate's commutable metros, or the country the
    employer's own posting is for when they don't search there
    (`countries.mark`), "" otherwise — and a
    `skip_decided` bool, the evaluator's own Skip (#183) read off the row's
    `Decision: Skip` mark (`_batch_common.skip_decided`).
    Returns [] if the file is missing or has no data rows."""
    if not applications_md.exists():
        return []
    rows = parse_applications_text(
        applications_md.read_text(encoding="utf-8"),
        easy_apply_urls=load_easy_apply_urls(applications_md.parent),
        commutable=commutable_area() if commutable is None else commutable,
        never=never_apply.listed(),
    )
    countries.mark(applications_md.parent.parent, rows)
    return rows


def _derive_fields(row: dict, *, easy_apply_urls: set[str], commutable, never=(),
                   vocabulary: tuple | None = None) -> dict:
    """Set the fields every reader ranks or filters on, derived from one row's
    cells. One helper because both parsers below produce the same row shape and
    the UI ranks whichever it gets, so a field added for one reaches the other.

    `area` is the #180 out-of-area label, from the `Work location:` mark the
    evaluation wrote into Notes. No empty-`commutable` guard: `out_of_area`
    already answers False when there are no commutable states, and restating
    that rule here would be a second place for "the gate is off" to be decided."""
    notes = row.get("notes", "")
    # The Report link cell → report number + path.
    row["report_num"], row["report_path"] = _report_link(row.get("report", ""))
    # The leading float of "4.2/5" → 4.2, for sorting.
    row["score_value"] = score_value(row.get("score", ""))
    row["status_canonical"] = canonical_status(row.get("status", ""), vocabulary)
    # The posting the row's newest evaluation names: the board's "Open posting"
    # link, never re-read out of Notes in app.js (#256), and sent back by it
    # with a status write, as the witness `row_locator` tells apart two
    # same-titled reqs by once a Refresh has renumbered them.
    row["posting_url"] = _row_url(row)
    # ...and the req id merge-tracker reads out of its Notes, the witness for
    # two reqs whose posting URLs are not the ones they were recorded with.
    row["req_id"] = _row_req(row)
    row["easy_apply"] = row["posting_url"] in easy_apply_urls
    row["area"] = area_verdict(work_location_from_notes(notes), commutable)
    row["skip_decided"] = skip_decided(notes)
    # An employer the person never applies to (filter.never_apply).
    row["never_apply"] = never_apply.matches(row.get("company"), never)
    return row


def parse_applications_text(text: str, *, easy_apply_urls: set[str] | None = None,
                            commutable=(), never=()) -> list[dict]:
    """Parse applications.md *text* into row dicts (see parse_applications for the
    shape). Split out so the offline-tracker merge can parse in-memory cloud and
    local trackers without a file. `easy_apply_urls` tags the easy_apply flag;
    omitted for callers (like the merge) that don't need it.

    `commutable` is the candidate's non-remote search-pass locations, and `area`
    is derived here for the same reason `easy_apply` is: it is a per-row fact
    every ranker needs — the digest, the handoff work-order and the UI's own
    table and Kanban — and deriving it once in the parser is what stops each of
    them growing its own copy of the rule (#180). The row carries the recorded
    FACT (`Work location:` in Notes, written at evaluation time) and the
    predicate runs HERE, against whatever commutable area is in effect now, so
    widening a search re-judges old rows instead of leaving frozen verdicts.
    It defaults to `()` — no derivation — because this half is the pure text
    parser the offline tracker merge runs over in-memory cloud and local
    trackers: that path compares cells, a derived field is not one, and
    resolving a search config off env and disk would make a documented pure
    merge depend on both. `parse_applications`, the file entry point every
    ranking caller uses, is where the default flips to "resolve it".

    `skip_decided` (#183) is derived here on the same terms and needs no config:
    the Notes mark is the fact, the newest-mark rule the verdict, so the
    work-order, the selector, the digest and the UI cannot disagree about it.
    `never_apply` is too, from `never`, the names in filter.never_apply, which
    defaults to none for `commutable`'s reason."""
    easy_apply_urls = easy_apply_urls or set()
    vocabulary = _load_states()
    rows: list[dict] = []
    for columns, cells in tracker_layout.data_rows(text):
        if len(cells) < len(columns):
            continue
        if len(cells) > len(columns):
            cells = _realign_cells(cells, columns)

        rows.append(_derive_fields(dict(zip(columns, cells)), easy_apply_urls=easy_apply_urls,
                                   commutable=commutable, never=never, vocabulary=vocabulary))

    return rows


def _row_identity(row: dict) -> str:
    """Cross-tracker identity key — the board's own normalized company::role
    (identity_key), not bridge's (raw lowercased cells) or merge-tracker.mjs's
    (its companiesMatch and role matcher). Cloud and local trackers number
    rows independently, so the number can't be the identity."""
    return f"{identity_key(row.get('company', ''))}::{identity_key(row.get('role', ''))}"


def _report_ints(values) -> set[int]:
    """Report numbers as a set of ints, dropping anything non-numeric.

    Numbers, not strings, because the pipeline mints them zero-padded
    (`f"{n:03d}"` in assign_job_numbers) while a renumber here used to emit
    `str(n)`, and trackers still carry those, as well as hand edits and links
    in other widths. A string membership test reads "43" as unclaimed against a
    cloud that holds "043" — so the very number this function's callers assign
    would be invisible to the next merge's collision check."""
    return {n for n in (_report_int(v) for v in values) if n is not None}


def _row_report_nums(rows: list[dict]) -> set[int]:
    """The report numbers a set of tracker rows link to."""
    return _report_ints(r["report_num"] for r in rows if r.get("report_num"))


def reconcile_trackers(
    cloud_md: str, local_md: str, cloud_report_nums: set[str],
    local_report_nums: set[str] = frozenset(),
    pushed: dict | None = None, waiting: dict | None = None,
) -> tuple[str, list[tuple[str, str]]]:
    """Merge the pulled cloud tracker with the durable local tracker.

    Cloud wins for any role present in both (it's the canonical pipeline output),
    so cloud rows — and their numbers and report links — are kept verbatim. Rows
    only in local (offline `Run local` results, an Add-Job, a second req for a
    title the cloud has, told apart from every cloud row of that title by req
    ids both carry and that differ, and not that row's job-board posting, or a
    job posted again after the re-check closed the cloud's) are preserved,
    renumbered to sit after the cloud max so row numbers stay unique. A
    local-only row whose report number collides with a cloud report
    is given a fresh number (max(used)+1) and its Report link rewritten; the
    (old filename, new filename) pair is returned so the caller can move that
    one file. Triage edits live in the overrides overlay, not here.

    `cloud_report_nums` is the set of report numbers whose FILES came down in
    the artifact; the cloud tracker's own rows are consulted as well, since the
    artifact is a per-run delta and need not carry a file for every number the
    cloud has minted. `local_report_nums` is the set of report numbers that
    exist as files in the local reports dir — passed so a renumber can't target
    an existing local file (including one orphaned by a cloud-shared row).
    `pushed` and `waiting` are the changes the trackers do not hold yet
    (`rows_as_shown`). Returns (merged_md, renames)."""
    cloud_rows = rows_as_shown(cloud_md, pushed, waiting)
    local_rows = rows_as_shown(local_md, pushed, waiting)

    # A local row is the cloud's when a cloud row is the same role (`_in_tracker`):
    # its company::role, and not two openings by req id (`_two_openings`). One
    # that is another opening than every cloud row of its title — merge-tracker
    # keeps such rows apart on exactly that — is kept: on company::role alone,
    # the cloud picking up one req deleted the row of the other, a person's
    # status on it included, while every override reader already told the two
    # apart. One naming the same job-board posting as a cloud row is that row,
    # whatever req ids the two Notes cells happen to yield, or the board kept a
    # second card for one posting. And one evaluated from a job posted again is
    # not the cloud's closed card for the old posting (`_posted_again`): folded
    # onto it, the open role and its report left the board (#328).
    cloud_by = _by_identity(cloud_rows)
    local_only = [r for r in local_rows if not _in_tracker(r, cloud_by)]
    if not local_only:
        return cloud_md, []

    # Which report numbers belong to the cloud. The artifact's report FILES are
    # no longer the whole answer: since issue #129 the daily artifact carries
    # only the reports that run minted, so a cloud report from a Refresh the
    # user missed (artifacts expire after a week) would look unclaimed, and a
    # local-only row holding that number would keep it — leaving the cloud row's
    # `[42](reports/42-….md)` link pointing at the local report. The cloud
    # tracker names every number it has ever used, so ask it too.
    cloud_claimed = _report_ints(cloud_report_nums) | _row_report_nums(cloud_rows)

    next_num = max(_report_ints(r.get("num") for r in cloud_rows), default=0)
    # A renumbered report must avoid every number already in use: cloud reports
    # (about to be copied in), every report referenced by a local row, and every
    # report file on local disk (orphans included). Seed the running max from all
    # three so an assigned number can't collide with any of them.
    reserved = cloud_claimed | _report_ints(local_report_nums) | _row_report_nums(local_rows)
    next_rep = max(reserved, default=0)

    # Emit rows in the CLOUD table's own layout, not the canonical order: rows
    # are appended to the cloud tracker, and a cloud tracker migrated to the Via
    # layout is 10 columns wide. A 9-cell row there is short, so the very next
    # parse drops it on the minimum-cell-count check — the local-only evaluation
    # would vanish from the UI and the handoff while its report sat on disk.
    columns = _header_columns(cloud_md)
    num_idx = columns.index("num")
    report_idx = columns.index("report") if "report" in columns else None

    renames: list[tuple[str, str]] = []
    new_lines: list[str] = []
    for row in local_only:
        next_num += 1
        cells = [row.get(c, "") for c in columns]
        cells[num_idx] = str(next_num)

        old_rep = row.get("report_num", "")
        if _report_int(old_rep) in cloud_claimed and report_idx is not None:
            next_rep += 1
            # Zero-padded as every report number is minted (`f"{n:03d}"`), so
            # a renumbered row does not read "#9" beside the board's "#004".
            new_rep = f"{next_rep:03d}"
            cells[report_idx] = _renumber_report_cell(cells[report_idx], old_rep, new_rep)
            # Name the file, not the number. A number can match two files in a
            # local reports dir — the cloud report a past Refresh copied in, and
            # a local-only one that happens to share it — and only this row's is
            # meant to move. Read the pair back out of the cell just rewritten,
            # so the rename and the link the tracker now carries cannot disagree.
            renames.append((Path(row["report_path"]).name,
                            Path(_report_link(cells[report_idx])[1]).name))
        new_lines.append("| " + " | ".join(cells) + " |")

    return _append_rows(cloud_md, new_lines), renames


def cards_taken_off(cloud_md: str, local_md: str, pushed: dict | None = None,
                    waiting: dict | None = None) -> list[dict]:
    """The local rows `reconcile_trackers` drops that the person would miss:
    evaluations of a posting no cloud row for the role holds, which the
    re-check had not closed. The cloud's card is open there, or a person's, so
    nothing says the job was posted again and one card is kept — but a pull
    must say which it took (#328)."""
    cloud_by = _by_identity(rows_as_shown(cloud_md, pushed, waiting))
    return [row for row in rows_as_shown(local_md, pushed, waiting)
            if (posting := _posting(_row_url(row))) and not _closed(row)
            and _in_tracker(row, cloud_by)
            and not any(posting in _postings(r) for r in cloud_by[_row_identity(row)])]


def _renumber_report_cell(cell: str, old: str, new: str) -> str:
    """Rewrite a `[old](reports/old-slug.md)` Report cell to use `new`, in both
    the link text and the filename prefix."""
    def repl(m: re.Match) -> str:
        text, path = m.group(1).strip(), m.group(2).strip()
        if text == old:
            text = new
        # Both filename shapes _REPORT_FILE_RE accepts: `NNN-slug.md` and the
        # slug-less `NNN.md`. Missing the second one is not cosmetic — the
        # rename pair is read back out of this cell, so a path left un-rewritten
        # produces a (same, same) self-rename and the incoming cloud file
        # overwrites the local-only report the renumber existed to protect.
        path = re.sub(rf"(^|/){re.escape(old)}(-|\.md$)", rf"\g<1>{new}\g<2>", path)
        return f"[{text}]({path})"
    return _REPORT_LINK_RE.sub(repl, cell)


def _append_rows(md: str, new_lines: list[str]) -> str:
    """Insert table-row lines right after the last existing table row, so they
    land inside the markdown table rather than after any trailing prose."""
    lines = md.splitlines()
    last = -1
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("|") and not _SEPARATOR_RE.match(s):
            last = i
    if last == -1:  # no table found — just append
        return md.rstrip("\n") + "\n" + "\n".join(new_lines) + "\n"
    lines[last + 1:last + 1] = new_lines
    return "\n".join(lines) + ("\n" if md.endswith("\n") else "")


_REPORT_FILE_RE = re.compile(r"^(\d+)(?:-.*)?\.md$")


def _report_numbers(reports_dir: Path) -> set[str]:
    """Leading report numbers of `NNN-slug.md` / `NNN.md` files in a reports dir."""
    if not reports_dir.is_dir():
        return set()
    nums = set()
    for f in reports_dir.glob("*.md"):
        m = _REPORT_FILE_RE.match(f.name)
        if m:
            nums.add(m.group(1))
    return nums


def sync_pulled_tracker(artifact_dir: Path, local_dir: Path, pushed: dict | None = None,
                        waiting: dict | None = None) -> dict:
    """Merge a downloaded pipeline artifact into the durable local career-ops.

    The offline-first core: makes local always hold the latest cloud tracker
    while preserving local-only rows (offline `Run local` results). Steps, in
    order — the order matters so a report-number collision can't clobber a
    local-only report:
      1. reconcile applications.md (cloud wins shared; keep + renumber local-only)
      2. rename the colliding local-only report files BEFORE copying cloud in
      3. copy cloud reports/ into local (cloud canonical for shared numbers)
      4. copy cloud pipeline.md into local
      5. write the merged applications.md

    Only writes to local on success; the caller skips this entirely on a failed
    download, so local is never wiped when offline. `pushed` and `waiting` are
    the changes neither tracker holds yet (`rows_as_shown`), and `taken_off` in
    the answer is the cards step 1 dropped that the caller must name
    (`cards_taken_off`)."""
    cloud_apps = artifact_dir / "data" / "applications.md"
    local_apps = local_dir / "data" / "applications.md"
    cloud_md = cloud_apps.read_text(encoding="utf-8") if cloud_apps.exists() else ""
    local_md = local_apps.read_text(encoding="utf-8") if local_apps.exists() else ""

    # A reports-only / malformed artifact (no usable cloud tracker) must NOT be
    # treated as "cloud has zero rows" — merging would renumber every local row
    # and write a header-less file over the durable tracker. Leave local intact.
    if not cloud_md.strip():
        return {"renames": [], "rows": len(parse_applications_text(local_md)),
                "skipped": "no-cloud-tracker"}

    cloud_reports = artifact_dir / "reports"
    local_reports = local_dir / "reports"
    merged, renames = reconcile_trackers(
        cloud_md, local_md,
        _report_numbers(cloud_reports), _report_numbers(local_reports), pushed, waiting)

    for old, new in renames:
        _rename_report_file(local_reports, old, new)
    if cloud_reports.is_dir():
        local_reports.mkdir(parents=True, exist_ok=True)
        for f in cloud_reports.glob("*.md"):
            shutil.copy2(f, local_reports / f.name)

    cloud_pipeline = artifact_dir / "data" / "pipeline.md"
    local_apps.parent.mkdir(parents=True, exist_ok=True)
    if cloud_pipeline.exists():
        shutil.copy2(cloud_pipeline, local_dir / "data" / "pipeline.md")

    atomic_write_text(local_apps, merged)
    return {"renames": renames, "rows": len(parse_applications_text(merged)),
            "taken_off": cards_taken_off(cloud_md, local_md, pushed, waiting)}


def _rename_report_file(reports_dir: Path, old: str, new: str) -> None:
    """Move a renumbered row's report file from `old` to `new` — both basenames,
    as reconcile_trackers read them out of the row's own Report link. No-op if
    the source isn't present (the row can outlive its file).

    Named files rather than a `{num}-*.md` glob: a number matches two files
    whenever local holds both a synced cloud report and a local-only one that
    shares it, and moving the cloud one breaks the tracker row that links to it."""
    src = reports_dir / old
    if src.is_file():
        src.rename(reports_dir / new)


def _addition_records(text: str) -> list[dict]:
    """The rows one tracker-additions file holds, keyed by `_TRACKER_COLUMNS`.

    A HEADED file (career-ops#3706: a label row, then one data row) is read by
    name, where a positional read lists its label line as a role. Its posting
    URL has a column of its own, while every reader of these dicts looks for it
    in Notes (`extract_url`, the board's "Open posting") — so it is composed in
    there on `_inject_url_into_notes`' terms for a row's own URL
    (`compose_notes`). Only that one is at hand here; the merge-time sanitizer
    prefers the one the pipeline queued, so until the merge runs a worker's
    careers-page URL, or a site its note cites, is what the board links to."""
    headed = headed_addition_row(text)
    if headed is not None:
        if "role" not in headed:
            return []
        row = {col: headed.get(col, "") for col in _TRACKER_COLUMNS}
        url = headed.get("url", "")
        if _NOTES_URL_RE.match(url):
            row["notes"] = compose_notes(row["notes"], url, has_notes_url)
        return [row]
    records = []
    for line in _addition_lines(text)[0]:        # non-blank, split as merge-tracker splits
        # maxsplit keeps the notes column intact even if it contains tabs.
        cells = line.split("\t", len(_TRACKER_COLUMNS) - 1)
        if len(cells) < len(_TRACKER_COLUMNS):
            continue
        records.append(dict(zip(_TRACKER_COLUMNS, [c.strip() for c in cells])))
    return records


def parse_tracker_additions(tracker_dir: Path) -> list[dict]:
    """Parse career-ops/batch/tracker-additions/*.tsv into row dicts.

    These are the raw per-evaluation rows the batch evaluator writes, one row
    per file (under a label row, from career-ops' own worker), before
    `merge-tracker.mjs` folds them into applications.md.
    We read them as a fallback so the UI shows results even when the merge
    step didn't run (e.g. node missing in the runner, or merge-tracker failed).

    Returns the same dict shape as parse_applications (with report_num,
    report_path, score_value), sorted by tracker number."""
    if not tracker_dir.exists():
        return []
    # Same easy_apply tagging as parse_applications, so the apply button gating
    # works in this fallback path too (career-ops/data is a sibling of batch/).
    easy_apply_urls = load_easy_apply_urls(tracker_dir.parent.parent / "data")
    commutable, never = commutable_area(), never_apply.listed()
    vocabulary = _load_states()
    rows: list[dict] = []
    for f in tracker_dir.glob("*.tsv"):
        for row in _addition_records(read_addition(f)):
            rows.append(_derive_fields(row, easy_apply_urls=easy_apply_urls,
                                       commutable=commutable, never=never, vocabulary=vocabulary))
    countries.mark(tracker_dir.parent.parent, rows)
    rows.sort(key=lambda r: _safe_int(r.get("num")))
    return rows


def _safe_int(s) -> int:
    try:
        return int(str(s).strip())
    except (ValueError, TypeError):
        return 0


def set_status_in_text(applications_md_text: str, num: str, new_status: str) -> str:
    """Return applications.md text with the Status cell of row `num` replaced.
    The one-cell case of `_edit_row_cells`, which documents the mechanics."""
    return _edit_row_cells(applications_md_text, num, status=new_status)


def append_note_in_text(applications_md_text: str, num: str, note: str, *,
                        dedupe: bool = True) -> str:
    """Return applications.md text with `note` appended to row `num`'s Notes
    cell (` — `-joined, the separator this pipeline's own notes use).
    `dedupe=False` appends even when `note` is already a clause of the cell —
    see `_edit_row_cells`."""
    return _edit_row_cells(applications_md_text, num, note=note, dedupe=dedupe)


def _is_mark(text: str) -> bool:
    """Whether `text` holds a mark `closed_by_recheck` reads."""
    return any(m.search(text) for m in (LIVENESS_CLOSED_RE, REOPENED_RE, BY_HAND_RE))


def _edit_row_cells(applications_md_text: str, num: str, *, status: str | None = None,
                    note: str | None = None, dedupe: bool = True) -> str:
    """Rewrite the Status cell and/or append to the Notes cell of row `num`.

    Operates at the line level — finds the table row whose first cell (the #
    column) equals `num` and rewrites only the cells asked for, leaving every
    other byte untouched. This avoids re-serializing the whole table (which could
    mangle notes containing special chars) and makes the change a minimal diff.
    The lines are split on "\\n" alone and rejoined with it, never
    `splitlines()`: that also breaks a line at U+2028, U+0085, a form feed and
    the other separators Python honours, so a cell holding one came back as two
    lines — its row split in two — a "\\r\\n" file came back "\\n" and a trailing
    blank line was dropped. Split on "\\n", each line keeps its own "\\r" (in the
    edge cell after the trailing pipe, rejoined as it was), and the file comes
    back byte for byte except the row edited.

    A note already in the cell as one of its own ` — ` clauses is not appended
    again (a Push applied twice must not stack its mark), unless it is a mark
    and a newer one follows it: closed, set back by hand and closed again in
    one day, the row read as Discarded by the person. `dedupe=False` is for
    a caller whose own test of "already there" is narrower than the whole cell:
    the #190 backfill wants a posting URL after the LAST Re-eval marker, and the
    same URL earlier in the cell is an older evaluation's, which is exactly the
    case the dedup would refuse (`_batch_common._backfill_report_urls`).

    The row and its cells are located through the table's OWN header, the same
    mapping every read path uses. This is the single MUTATING path, and it was
    the last one reading fixed slots: Push's identity lookup handed it a num
    it found by header name, so against a table whose `#` is not first the
    lookup succeeded and the write then matched nothing — the local edit
    silently no-opped while the cloud push still fired, leaving the two
    diverged.

    Returns the text unchanged if the row isn't found."""
    want = str(num).strip()
    columns = _header_columns(applications_md_text)
    # +1 because splitting on "|" puts an empty cell before the leading pipe.
    num_idx = columns.index("num") + 1
    status_idx_default = columns.index("status") + 1
    notes_idx_default = columns.index("notes") + 1 if "notes" in columns else None
    report_idx = columns.index("report") + 1 if "report" in columns else None
    out_lines = []
    changed = False
    for line in applications_md_text.split("\n"):
        if not changed and line.lstrip().startswith("|"):
            # Split preserving structure: leading/trailing pipes produce empty
            # edge cells we must keep so indices stay aligned on re-join.
            parts = line.split("|")
            cells = [p.strip() for p in parts]
            if (len(parts) > max(num_idx, status_idx_default)
                    and cells[num_idx] == want and cells[num_idx] not in ("#", "")):
                # Anchor on the Report link where the layout has one: it is
                # always [num](path), so it survives extra cells the LLM may have
                # injected (e.g. "Role | Remote") shifting everything right. The
                # same shift applies to every cell after the injection.
                shift = 0
                if report_idx is not None:
                    for pi, p in enumerate(parts):
                        if _REPORT_CELL_RE.match(p.strip()):
                            shift = pi - report_idx
                            break
                if status is not None:
                    parts[status_idx_default + shift] = f" {status} "
                if note and notes_idx_default is not None:
                    idx = notes_idx_default + shift
                    # The last part is what follows the trailing pipe ("", or a
                    # "\r"). And a mark already in the cell (as its own ` — `
                    # clause) is not appended again unless `dedupe` is off or a
                    # newer mark follows it: a Push applied twice (a cancelled,
                    # re-run dispatch) must not stack it.
                    existing = parts[idx].strip() if idx < len(parts) - 1 else None
                    if existing is not None and (
                            not dedupe or note not in [c.strip() for c in existing.split(" — ")]
                            or (_is_mark(note) and _is_mark(existing.rpartition(note)[2]))):
                        parts[idx] = f" {existing} — {note} " if existing else f" {note} "
                line = "|".join(parts)
                changed = True
        out_lines.append(line)
    return "\n".join(out_lines)


def load_jobs(career_ops: Path) -> dict:
    """Load tracker rows for the UI, preferring the merged applications.md and
    falling back to raw tracker-additions when it's missing or empty.

    Returns {"rows": [...], "source": "applications" | "tracker-additions" | "none"}
    so the UI can tell the user when it's showing unmerged eval output."""
    apps_md = career_ops / "data" / "applications.md"
    rows = parse_applications(apps_md)
    if rows:
        return {"rows": rows, "source": "applications"}

    tracker_dir = career_ops / "batch" / "tracker-additions"
    rows = parse_tracker_additions(tracker_dir)
    if rows:
        return {"rows": rows, "source": "tracker-additions"}

    return {"rows": [], "source": "none"}


# `find_report_file` is imported above from `pipeline._batch_common` and
# re-exported here for server.py: the merge-time sanitizer and the report
# readers share the one lookup (#162), as they share `_report_link` and
# `_report_int`. The lock-vs-report distinction — that resolver SKIPS
# `NNN-RESERVED.md`, `max_report_num` must COUNT it — is written down there.


# What a link or image in a report may point at. An allowlist, not a list of
# the dangerous ones (javascript:, data:, vbscript:, ...): the next scheme a
# browser runs does not have to be known to be dropped. ASCII-only, as a
# browser parses a scheme, so a non-ASCII letter reads as relative here exactly
# as it does there.
_REPORT_URL_SCHEMES = frozenset({"http", "https", "mailto"})
_URL_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*):")


def _report_url_is_safe(value: str) -> bool:
    """Whether a rendered href/src may stay. Judged on what the BROWSER will
    read, not on the attribute as Python-Markdown holds it: its serializer
    leaves an entity in an attribute as it is, so `&#106;avascript:` and
    `javascript&colon;` reach the page as entities and the browser decodes them
    into `javascript:` — hence the unescape — and a URL parser drops tabs and
    newlines anywhere and C0 controls and spaces at the start. A value still
    holding STX/ETX after Python-Markdown's own unescape pass is a stash
    placeholder its raw-HTML postprocessor would expand inside the attribute,
    so it is no URL at all."""
    import html as _html
    from markdown import util as _md_util
    value = value.replace(_md_util.AMP_SUBSTITUTE, "&")
    if _md_util.STX in value or _md_util.ETX in value:
        return False
    value = re.sub(r"[\t\n\r]", "", _html.unescape(value))
    value = value.lstrip("".join(chr(c) for c in range(0x21)))
    m = _URL_SCHEME_RE.match(value)
    return m is None or m.group(1).lower() in _REPORT_URL_SCHEMES


def _report_markdown():
    """A Markdown converter that renders a report's raw HTML as text and drops
    a link or image URL `_report_url_is_safe` refuses. A report is written by a
    model reading an untrusted job posting, and the page puts this HTML in with
    innerHTML, so a `<script>`, an `<img onerror>` or a `javascript:` link
    copied out of a posting would run in the board's origin, with every route
    the page can call. Raises ImportError without the `markdown` package, and
    LookupError when a release has renamed the raw-HTML processors this
    removes — the caller then falls back to escaped text rather than render
    HTML it can no longer vouch for. A fresh instance per call: a Markdown
    instance holds state across a conversion, and the UI renders from a pool
    of threads."""
    import markdown as _md
    from markdown.treeprocessors import Treeprocessor

    class _DropUnsafeUrls(Treeprocessor):
        def run(self, root):
            for el in root.iter():
                for attr in ("href", "src"):
                    value = el.get(attr)
                    if value is not None and not _report_url_is_safe(value):
                        del el.attrib[attr]

    md = _md.Markdown(extensions=["tables", "fenced_code"])
    try:
        # Python-Markdown's own documented way to stop passing raw HTML
        # through: the block preprocessor and the inline pattern. Without them
        # the serializer escapes the tags as it does any other text.
        md.preprocessors.deregister("html_block")
        md.inlinePatterns.deregister("html")
    except ValueError as exc:
        raise LookupError(f"markdown's raw-HTML processors were renamed: {exc}") from exc
    # Below 'unescape' (priority 0), so a backslash-escaped character in a URL
    # is judged as the character the page will receive.
    md.treeprocessors.register(_DropUnsafeUrls(md), "drop_unsafe_urls", -10)
    return md


def render_report_html(report_path: Path) -> str:
    """Render a report's markdown to HTML that is safe to insert as markup:
    raw HTML in the report comes out as escaped text, and a link or image keeps
    its URL only when it is http, https, mailto or relative (`_report_markdown`
    says why). Falls back to an escaped <pre> block if the `markdown` package
    isn't installed (keeps the UI usable without the optional dependency, just
    unstyled), or if it can no longer be made to escape raw HTML."""
    return render_markdown_html(report_path.read_text(encoding="utf-8"))


def render_markdown_html(text: str) -> str:
    """render_report_html over markdown already read: the same inert render,
    and the same escaped <pre> fallback."""
    try:
        md = _report_markdown()
    except (ImportError, LookupError):
        import html as _html
        return f"<pre>{_html.escape(text)}</pre>"
    return md.convert(text)


# Python-Markdown's list markers, and only those: `1)` is text to it.
_LIST_ITEM_LINE_RE = re.compile(r"^([ \t]*)([-*+]|\d{1,9}\.)([ \t]+)")
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
# A quote or table row at the margin, which ends the lists above it here.
_ENDS_A_LIST_RE = re.compile(r"^[>|]")
# How deep a list is widened: past it an item is put beside the deepest level,
# so no line gains more than four spaces a level of it however deep the text
# nests, and the copy stays within a constant of the file's size.
_MAX_LIST_DEPTH = 8


def _breaks_the_block(indent: int, rest: str) -> bool:
    """A line Python-Markdown splits a block at, wherever it sits in one, so
    it ends any list above it and an item may follow it straight away: a `#`
    heading at the margin, or a rule (`---`, `* * *`) indented under four."""
    if indent == 0 and rest.startswith("#"):
        return True
    marks = rest.replace(" ", "").replace("\t", "")
    return indent < 4 and len(marks) >= 3 and marks[0] in "-*_" and marks == marks[0] * len(marks)


def widen_list_nesting(text: str) -> str:
    """`text` with its nested lists four spaces a level, the one nesting
    Python-Markdown reads: models write CommonMark's two or three spaces under
    a list item ("1. A question" over "   - its answer"), which renders as a
    flat list where every answer reads as another question. A copy for
    rendering only — the file keeps what the model wrote, which career-ops'
    viewer and a download read as written.

    A list item indented past the marker of the item above it is that item's
    child, and is put four spaces past where its parent now is; after a blank
    line, an indented paragraph is the item's own and is put at its content.
    A list opens only where Python-Markdown opens one — after a blank line, a
    heading, a rule or a fence, never straight under a paragraph, quote or
    table row, where an item line is that text's next line — so nothing is
    moved four spaces in under text Python-Markdown never read as a list,
    which made it a code block. A line straight after another (a lazy
    continuation) is left where it is; an indented code block at the margin
    is left as written; a fence moves with the line it opens on and its
    contents are never read, closing on its own marker as Python-Markdown
    closes one at the margin; and a heading, rule or fence at the margin, or a
    quote or table row there, ends the lists. Lists deeper than
    _MAX_LIST_DEPTH are flattened to it."""
    out: list[str] = []
    stack: list[tuple[int, int, int]] = []   # (marker indent, content column, new content column)
    fence = None             # (the open fence's marker, whether it opened at the margin, its move)
    code = False             # inside an indented code block at the margin
    after_blank = True
    prev_text = False        # outside any list, the last line was text an item would continue

    def moved(line: str, indent: int, rest: str, shift: int) -> str:
        return " " * max(0, indent + shift) + rest if rest and shift else line

    for line in (text or "").split("\n"):
        lead = len(line) - len(line.lstrip(" \t"))
        indent = len(line[:lead].expandtabs(4))
        rest = line[lead:]
        if fence is not None:
            marker, margin, shift = fence
            out.append(moved(line, indent, rest, shift))
            if (line.rstrip(" ") if margin else line.strip(" \t")) == marker:
                fence = None
                prev_text = not margin and not stack
                after_blank = False
            continue
        if code:
            if not rest or indent >= 4:
                out.append(line)
                after_blank = not rest
                continue
            code, prev_text = False, False         # the code block ended its block
        if not rest:
            out.append(line)
            after_blank, prev_text = True, False
            continue
        breaks = _breaks_the_block(indent, rest)
        fenced = _FENCE_RE.match(line)
        if not stack and indent >= 4 and (after_blank or not prev_text) and not fenced:
            out.append(line)                     # an indented code block, as written
            code, after_blank, prev_text = True, False, False
            continue
        item = None if breaks or fenced else _LIST_ITEM_LINE_RE.match(line)
        if item and not stack and prev_text:
            item = None                          # the text above's next line, not a list
        new = indent
        if item:
            while stack and indent <= stack[-1][0]:
                stack.pop()
            if len(stack) >= _MAX_LIST_DEPTH:
                new = stack.pop()[2] - 4         # no deeper: beside the deepest level
            else:
                new = stack[-1][2] if stack else 0
            content = len(item.group(0).expandtabs(4)) - indent
            stack.append((indent, indent + content, new + 4))
        elif not after_blank:
            pass                                 # a lazy continuation: where it is
        elif indent == 0 or not stack:
            stack.clear()
        else:
            while stack and indent <= stack[-1][0]:
                stack.pop()
            if stack:
                new = stack[-1][2] + max(0, indent - stack[-1][1])
        margin_fence = bool(fenced) and indent == 0
        if breaks or margin_fence or (indent == 0 and _ENDS_A_LIST_RE.match(rest)):
            stack.clear()
        if fenced:
            fence = (fenced.group(1), margin_fence, new - indent)
        out.append(" " * new + rest if new != indent else line)
        after_blank = False
        prev_text = not stack and not breaks and not margin_fence
    return "\n".join(out)
