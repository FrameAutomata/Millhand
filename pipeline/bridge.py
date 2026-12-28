"""Bridge filtered_jobs.csv into career-ops's data/pipeline.md.

Mirrors scan.mjs's output format:
  - Appends `- [ ] {url} | {company} | {title}` lines under `## Pendientes`
  - Records new entries in `data/scan-history.tsv` for dedup
  - Skips URLs already in scan-history.tsv, pipeline.md, or applications.md

The user then runs `/career-ops pipeline` in their AI CLI to evaluate the queue."""

import html
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from pipeline._batch_common import (
    board_meta_from_row, extract_req_id, marked_req_ids, parse_date_posted, read_url_set,
    recheck_discarded, req_identity,
)
from pipeline.app.data import _load_states
from pipeline.career_ops_map import is_unread
from pipeline.remote_signal import _LOG_LIMIT, describe_dropped
from pipeline.rowio import read_rows
from pipeline.tracker_layout import data_rows
from pipeline.stdio import line_buffer_stdout

ROOT = Path(__file__).resolve().parent.parent
FILTERED_PATH = ROOT / "output" / "filtered_jobs.csv"

PIPELINE_MD = "data/pipeline.md"
SCAN_HISTORY = "data/scan-history.tsv"
APPLICATIONS_MD = "data/applications.md"

# Every value the `status` column of scan-history.tsv may carry. The single
# source of truth: append_to_scan_history refuses anything else, so a new
# status is added here, with its gloss, before any stage can write it.
#
#   added             bridge queued the URL for evaluation (permanent)
#   screened-dead     screen's liveness check found the posting gone (permanent —
#                     only positive evidence of removal produces it)
#   screened-offsite  screen's remote-consistency guard dropped a board-flagged
#                     remote row whose JD is on-site somewhere the user's passes
#                     and location lists do not reach (pipeline.remote_signal);
#                     expires, see SCAN_HISTORY_EXPIRY
#   repeat            bridge left the posting out as a repeat of a role with the
#                     same company and title. It counts as seen only while the
#                     tracker still holds that role (load_seen), and expires
SCAN_HISTORY_STATUSES = ("added", "screened-dead", "screened-offsite", "repeat")

# How long load_seen treats a status as seen, in days; a status absent here is
# seen forever. An off-site drop is a judgement about the user's search passes
# as much as about the posting, so it is re-fetched once after sixty days
# rather than hidden forever when they broaden their locations later.
# `added` and `screened-dead` stay permanent: one is a role already in the
# queue or tracker, the other a posting that is gone. A repeat is looked at
# again after two weeks because the line does not say which opening it repeated:
# when that one closes and another of the same title is on the board, the title
# alone would go on hiding it.
SCAN_HISTORY_EXPIRY = {"screened-offsite": 60, "repeat": 14}
# One exception to that, for lines already written. Until the end of December
# 2026 screen read a closure out of a live LinkedIn posting's description, and
# a line does not say why it was written. So a LinkedIn `screened-dead` line
# from before this day does not count as seen: a posting the search still
# returns is fetched again, and is queued, or recorded again under a later
# date. The day is two weeks after the fix, for copies updated late; until it,
# a closed posting the search keeps returning is fetched every run.
LINKEDIN_DEAD_TRUSTED_FROM = date(2027, 1, 8)
# Deduped, append-only list of URLs that came from an easy_apply search pass.
# JobSpy returns no per-job "easy apply" flag, so this URL-keyed side channel is
# how the pass-level flag reaches the UI (which gates the Indeed SmartApply
# apply button on it). The UI reads it via pipeline/app/data.py.
EASY_APPLY_URLS = "data/easy-apply-urls.txt"

# Full job descriptions can be tens of KB. We keep the structured copy in
# career-ops/batch/jds/{id}.txt and only embed a preview in pipeline.md.
DESCRIPTION_PREVIEW_CHARS = 500


def _find_section(text: str, markers: tuple[str, ...]) -> re.Match | None:
    """The first of `markers` present in `text` as a heading, as a Match — so the
    caller gets the heading's position from the same scan that found it.

    Matches the heading as a PREFIX of its line, not the whole line: real files
    carry counts and qualifiers ("## Pendientes (3)", "## Pending URLs"), and
    requiring an exact line means finding nothing and appending a second pending
    section — the split queue this lookup exists to avoid."""
    return next(filter(None, (re.search(rf"^{re.escape(m)}\b.*$", text, re.MULTILINE)
                              for m in markers)), None)


def _parse_applications_md(
    text: str, req_ids: dict[str, set[str]] | None = None, set_on_the_board=(),
) -> tuple[set[str], set[str]]:
    """Walk applications.md once. Return (urls, company::role pairs). `req_ids`,
    when given, is filled with each pair's req ids, "" among them for a row
    marked with none.

    The pairs are what stage-2 dedup drops a new URL for, so they exclude the
    rows whose Discard was the liveness re-check's (#163): that Discard means
    the POSTING died, and a same-titled re-post of the opening is exactly the
    row that should be evaluated again — its re-eval lands on the old row, which
    the merge reopens, or on a row of its own. A Discard a person made carries
    no mark and stays a decision, as does every other status — and so does one
    the person has since set on the board and this file does not say yet:
    `set_on_the_board` holds those rows' numbers
    (`state_sync.statuses_set_on_the_board`)."""
    urls: set[str] = set()
    roles: set[str] = set()

    # URLs can appear anywhere — links, table cells, raw markdown. Use the same
    # cheap regex the original code used.
    urls.update(re.findall(r"https?://[^\s|)]+", text))

    # Company and Role by name, through the shared walk — career-ops has two
    # supported layouts and the Via one shifts Role right by one. The UI's parser
    # uses the same walk, so the two can't disagree about a row's identity.
    # Zipping is the width guard: a row too short to reach Role has no Role.
    vocabulary = _load_states()             # once per walk, not per row
    for columns, cols in data_rows(text):
        row = dict(zip(columns, cols))
        company, role = row.get("company", "").lower(), row.get("role", "").lower()
        if not (company and role):
            continue
        if (recheck_discarded(row.get("status", ""), row.get("notes", ""), vocabulary)
                and row.get("num", "").strip() not in set_on_the_board):
            continue
        roles.add(f"{company}::{role}")
        if req_ids is not None:
            req_ids.setdefault(f"{company}::{role}", set()).update(
                marked_req_ids(row.get("notes", "")) or {""})

    return urls, roles


def _role_key(company: str, title: str) -> str:
    return f"{company.strip().lower()}::{title.strip().lower()}"


def _expired(fields: list[str], expire_days: dict[str, int], today: date) -> bool:
    """Whether a scan-history line's status has aged out of the seen set, or
    is a LinkedIn closure from before LINKEDIN_DEAD_TRUSTED_FROM.

    Columns are url, first_seen, portal, title, company, status. A line too
    short to carry a status, or whose date does not parse, is treated as
    permanent — the older, stricter reading — rather than as expired."""
    if len(fields) < 6 or not expire_days:
        return False
    try:
        first_seen = date.fromisoformat(fields[1].strip())
    except ValueError:
        return False
    status = fields[5].strip()
    if (status == "screened-dead" and first_seen < LINKEDIN_DEAD_TRUSTED_FROM
            and "linkedin.com/" in fields[0].lower()):
        return True
    days = expire_days.get(status)
    return days is not None and today - first_seen >= timedelta(days=days)


def load_seen(
    career_ops: Path,
    expire_days: dict[str, int] | None = None,
    *,
    today: date | None = None,
    req_ids: dict[str, set[str]] | None = None,
) -> tuple[set[str], set[str]]:
    """Return (seen_urls, seen_company_roles) merged across all dedup sources.

    `expire_days` maps a scan-history status to the number of days after which
    its lines stop counting as seen — default SCAN_HISTORY_EXPIRY, so an
    off-site drop is re-fetched once after sixty days while `added` and,
    LINKEDIN_DEAD_TRUSTED_FROM's exception aside,
    `screened-dead` stay permanent. Pass {} for the older read-everything
    behaviour. `today` is for tests. `req_ids` is `_parse_applications_md`'s.

    A `repeat` line counts only while its company and title are among the
    roles returned here. Once the re-check closes the role it repeated, that
    posting may be the one still open, and must be read again."""
    urls: set[str] = set()
    roles: set[str] = set()
    repeats: list[tuple[str, str]] = []     # (url, company::title)
    expire = SCAN_HISTORY_EXPIRY if expire_days is None else expire_days
    today = today or date.today()

    hist = career_ops / SCAN_HISTORY
    if hist.exists():
        with open(hist, "r", encoding="utf-8") as f:
            next(f, None)  # header
            for line in f:
                fields = line.rstrip("\n").split("\t")
                url = fields[0].strip()
                if not url or _expired(fields, expire, today):
                    continue
                if len(fields) > 5 and fields[5].strip() == "repeat":
                    repeats.append((url, _role_key(fields[4], fields[3])))
                else:
                    urls.add(url)

    pipe = career_ops / PIPELINE_MD
    if pipe.exists():
        text = pipe.read_text(encoding="utf-8")
        urls.update(re.findall(r"- \[[ x]\] (https?://\S+)", text))

    apps = career_ops / APPLICATIONS_MD
    if apps.exists():
        text = apps.read_text(encoding="utf-8")
        from pipeline import state_sync     # lazy: only this read needs the board's side
        app_urls, app_roles = _parse_applications_md(
            text, req_ids, state_sync.statuses_set_on_the_board(apps))
        urls.update(app_urls)
        roles.update(app_roles)

    urls.update(url for url, key in repeats if key in roles)
    return urls, roles


# Back-compat aliases — tests call these directly.
def load_seen_urls(career_ops: Path, expire_days=None, *, today=None) -> set[str]:
    return load_seen(career_ops, expire_days, today=today)[0]


def load_seen_company_roles(career_ops: Path) -> set[str]:
    return load_seen(career_ops)[1]


def _safe_description(raw: str) -> str:
    """Truncate to a preview length and escape HTML, including stripping any
    literal </details> tokens that would break the surrounding block."""
    text = raw.strip()
    if len(text) > DESCRIPTION_PREVIEW_CHARS:
        text = text[:DESCRIPTION_PREVIEW_CHARS].rstrip() + "..."
    # html.escape covers &, <, >, ", '. Belt-and-suspenders on </details> in
    # case any future change loosens the escape.
    text = html.escape(text, quote=True)
    return text.replace("</details>", "&lt;/details&gt;")


def append_to_pipeline(career_ops: Path, offers: list[dict]) -> None:
    pipe = career_ops / PIPELINE_MD
    pipe.parent.mkdir(parents=True, exist_ok=True)

    def format_offer(o: dict) -> str:
        lines = [f"- [ ] {o['url']} | {o['company']} | {o['title']}"]
        if o.get("description"):
            desc = _safe_description(o["description"])
            lines.append(f"  <details><summary>Description</summary>\n\n  {desc}\n\n  </details>")
        return "\n".join(lines)

    block = "\n" + "\n".join(format_offer(o) for o in offers) + "\n"

    if not pipe.exists():
        # Fresh file: our own heading. career-ops reads both spellings.
        pipe.write_text(f"# Pipeline\n\n## Pendientes\n{block}\n", encoding="utf-8")
        return

    text = pipe.read_text(encoding="utf-8")
    # career-ops writes the pending/processed headings in English now and reads
    # both spellings (scan.mjs `PENDING_MARKERS`, reconcile-pipeline.mjs
    # `PENDING_RE`). Match the file's own heading rather than only our Spanish
    # one: against a pipeline.md that scan.mjs created, looking for "Pendientes"
    # alone finds nothing and appends a SECOND pending section, splitting the
    # queue in two. Write ours only when the file has neither.
    pending = _find_section(text, ("## Pendientes", "## Pending"))
    if pending is None:
        processed = _find_section(text, ("## Procesadas", "## Processed"))
        insert_at = processed.start() if processed else len(text)
        text = text[:insert_at] + f"\n## Pendientes\n{block}\n" + text[insert_at:]
    else:
        next_section = text.find("\n## ", pending.end())
        insert_at = next_section if next_section != -1 else len(text)
        text = text[:insert_at] + block + text[insert_at:]

    pipe.write_text(text, encoding="utf-8")


def append_to_scan_history(
    career_ops: Path,
    entries: list[dict],
    today: str,
    status: str = "added",
) -> None:
    """Append rows to scan-history.tsv.

    `status` is the value written in the final column and must be one of
    SCAN_HISTORY_STATUSES (glossed there): the default "added" for bridge's
    normal flow, "screened-dead" for a posting screen's liveness check found
    gone, "screened-offsite" for a board-flagged remote row screen's remote-
    consistency guard judged on-site elsewhere — far from every non-remote
    pass, or in a location filter's lists refuse — and "repeat" for a posting
    bridge left out as one. Anything else raises ValueError before a line is
    written, so a misspelling cannot mint a new status that load_seen would
    then treat as permanent.

    Each entry must have `url`, `title`, `company`."""
    if status not in SCAN_HISTORY_STATUSES:
        raise ValueError(
            f"unknown scan-history status {status!r}; "
            f"expected one of {', '.join(SCAN_HISTORY_STATUSES)}"
        )
    hist = career_ops / SCAN_HISTORY
    hist.parent.mkdir(parents=True, exist_ok=True)
    if not hist.exists():
        hist.write_text("url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n", encoding="utf-8")
    with open(hist, "a", encoding="utf-8") as f:
        for e in entries:
            # A tab or line break in a scraped title would move the status out
            # of its column, and a line without one is permanent.
            title, company = (re.sub(r"[\t\r\n]+", " ", e[k]) for k in ("title", "company"))
            f.write(f"{e['url']}\t{today}\tjobspy\t{title}\t{company}\t{status}\n")


def is_easy_apply_row(row) -> bool:
    """True if a filtered_jobs.csv row came from an easy_apply pass. pandas wrote
    the bool column as the string "True"; shared by the screen and bridge stages."""
    return (row.get("easy_apply") or "").strip().lower() == "true"


def load_easy_apply_urls(career_ops: Path) -> set[str]:
    """The set of easy-apply URLs recorded so far (empty if none yet)."""
    return read_url_set(career_ops / EASY_APPLY_URLS)


def append_easy_apply_urls(career_ops: Path, urls) -> None:
    """Append new (non-blank, not-already-recorded) URLs to the easy-apply set.
    Append-only and deduped, so re-runs that re-encounter the same easy_apply
    listing are cheap no-ops."""
    existing = load_easy_apply_urls(career_ops)
    fresh = [u.strip() for u in urls if u and u.strip() and u.strip() not in existing]
    if not fresh:
        return
    # dict.fromkeys dedupes within this batch while preserving order.
    path = career_ops / EASY_APPLY_URLS
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for u in dict.fromkeys(fresh):
            f.write(u + "\n")


def _is_repeat(req: str, known: set[str]) -> bool:
    """Whether a posting stating `req` ("" for none) repeats a role whose
    postings state `known`. Only an employer's own id on every one of them, and
    a different one here, makes it another opening: the other board's copy and a
    re-post share the title too, and most postings state no id."""
    return bool(known) and (not req or "" in known or req in known)


def _report_repeats(rows: list[dict]) -> None:
    """Name the postings left out as repeats: scan-history records only that
    they were, and no other log line says so."""
    if not rows:
        return
    print(f"[bridge] left out {len(rows)} posting(s) as repeats of a role with the same company "
          "and title. Two are kept only when each states a requisition id of its own:")
    for row in rows[:_LOG_LIMIT]:
        print(f"[bridge]   {describe_dropped(row)} · {(row.get('job_url') or '').strip()}")
    if len(rows) > _LOG_LIMIT:
        print(f"[bridge]   … and {len(rows) - _LOG_LIMIT} more")


def run(career_ops_path: Path) -> list[dict]:
    # Checked before the rows, deliberately: a misconfigured CAREER_OPS_PATH is
    # the user's .env, not their scrape, and the no-rows branch below returns
    # cleanly — so testing rows first would answer "run filter first" to someone
    # whose actual fault is a path that doesn't exist. read_rows treats one more
    # shape as empty than the old size test did, which widened that window.
    if not career_ops_path.exists():
        raise FileNotFoundError(
            f"career-ops not found at {career_ops_path}. "
            "Run ./setup.sh or set CAREER_OPS_PATH in .env."
        )

    rows = read_rows(FILTERED_PATH)
    if not rows:
        print("[bridge] no filtered_jobs.csv — run filter first (or nothing passed the threshold)")
        return []

    known: dict[str, set[str]] = {}         # company::title -> the req ids stated for it
    seen_urls, _ = load_seen(career_ops_path, req_ids=known)

    new_postings = []
    unread = 0
    ids_here: dict[str, set[str]] = {}      # the same, for this run's postings alone
    easy_apply_urls = []
    for row in rows:
        url = (row.get("job_url") or "").strip()
        title = (row.get("title") or "").strip()
        company = (row.get("company") or "").strip()
        # Record easy-apply URLs from the full file — independent of the
        # tracker-dedup below — so a listing already in scan-history still
        # gets its SmartApply flag persisted for the UI. (Screen also
        # records these pre-dedup; this covers a --skip-screen run.)
        if url and is_easy_apply_row(row):
            easy_apply_urls.append(url)
        if not url or not title or not company:
            continue
        if url in seen_urls:
            continue
        if is_unread(row):              # a --skip-screen run, or liveness off
            unread += 1
            continue
        seen_urls.add(url)
        key = _role_key(company, title)
        description = (row.get("description") or "").strip()
        req = req_identity(extract_req_id(description))
        if req:
            ids_here.setdefault(key, set()).add(req)
        new_postings.append((row, url, title, company, key, description, req))

    new_offers = []
    repeats = []
    for row, url, title, company, key, description, req in new_postings:
        # One stating no id is left to the openings that do, when this run has
        # two: queued first, it would fold them both into itself.
        if (_is_repeat(req, known.get(key, set()))
                or (not req and len(ids_here.get(key, ())) > 1)):
            repeats.append(row)
            continue
        known.setdefault(key, set()).add(req)
        date_posted_str = (row.get("date_posted") or "").strip()

        new_offers.append({
            "url": url,
            "title": title,
            "company": company,
            "description": description,
            "date_posted": date_posted_str,
            # The board's location and salary (#205), for batch_prep's
            # sidecar. pipeline.md and scan-history never read it.
            "board": board_meta_from_row(row),
        })

    append_easy_apply_urls(career_ops_path, easy_apply_urls)
    _report_repeats(repeats)
    if repeats:
        # So screen skips them before its fetch: unrecorded, every one the
        # search went on returning was fetched again on every run, out of the
        # same LinkedIn allowance new postings are read with.
        append_to_scan_history(
            career_ops_path,
            [{"url": row["job_url"].strip(), "title": row["title"], "company": row["company"]}
             for row in repeats],
            date.today().isoformat(), status="repeat")
    if unread:
        print(f"[bridge] left out {unread} career-ops Map job(s) with no description yet; "
              "the screen stage reads those, and it did not run")

    if not new_offers:
        print("[bridge] no new offers to add (all duplicates)")
        return []

    # Newest first; unparseable / missing dates sort to the end.
    def sort_key(offer: dict) -> tuple:
        parsed = parse_date_posted(offer.get("date_posted") or "")
        return (0, parsed) if parsed is not None else (1, datetime.min)

    new_offers.sort(key=sort_key, reverse=True)

    today = date.today().isoformat()
    append_to_pipeline(career_ops_path, new_offers)
    append_to_scan_history(career_ops_path, new_offers, today)
    print(f"[bridge] added {len(new_offers)} offers to {career_ops_path / PIPELINE_MD}")
    return new_offers


if __name__ == "__main__":
    line_buffer_stdout()

    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
        os.environ.get("CAREER_OPS_PATH", ROOT / "career-ops")
    )
    run(path.resolve())
