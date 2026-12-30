"""What the daily's artifact carries for the apply kits of a local copy or a
hosted board (#299): job descriptions, and the employer's own posting.

The daily's evaluations reach a local install as reports and tracker rows, while
the descriptions they were made from stay in the pipeline-state cache
(`batch/jds`). Without one, a kit, a cover letter or a second opinion is written
from the report alone, and only a LinkedIn posting can be read again. A hosted
board has no jobspy, so it can ask Indeed neither for a description nor for the
employer's link, and a kit there guessed at the form's questions.

Both ends live here so they cannot disagree on the layout,
`jds/<kit key>.txt` and `jds/<kit key>.json`:

  stage   in the daily, after `run_artifact stage`: put into the artifact tree
          the descriptions of THIS RUN's roles at or above APPLY_MIN_SCORE and of
          the best OPEN_ROLES still open, and what `employer_posting` finds for
          the Indeed ones among them — `batch/jds` accumulates, so it is never
          uploaded as a directory (#129).
  save    on Refresh and Push: keep each as that kit's `jd.txt`, never over one
          already there, and `employer.json`, over an older one.

The employer's site is asked from the daily and not from the board, whose fetches
have to stay off the home network it sits in.

The files are named by posting (`kit_files.kit_key`, 16 hex) rather than by
queue id, which is reused. A description is untrusted text from a posting: it is
only ever stored, and `save` takes nothing whose name is not a kit key.

    python -m pipeline.artifact_jds --root career-ops --manifest M --into DIR
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pipeline import kit_files
from pipeline._batch_common import (
    APPLY_MIN_SCORE, BATCH_API_STATE, atomic_write_text, jd_cache_path,
    load_state, read_text,
)
from pipeline.screen import board_posting_key, indeed_job_key, posting_key
from pipeline.stdio import line_buffer_stdout

# Under the artifact's root, beside data/ and reports/.
JDS_DIR = "jds"
# The most of one description that is staged or kept. Far above any real
# posting; it bounds what one odd row can add to the artifact.
MAX_CHARS = 30_000
# How many open roles' files go along each day, best first. A cap, because every
# artifact is kept for a week and the list of open roles only grows. 179 of them
# took 36 seconds and 0.4 MB, zipped (2026-12-30). A hosted board can't fill in the
# form of an Indeed role past it, having nowhere else to learn where the form is.
OPEN_ROLES = 300


def _log(msg: str) -> None:
    print(f"[jds] {msg}")


def _put(into: Path, job, text: str) -> bool:
    dest = into / JDS_DIR / f"{kit_files.kit_key(job.url, job.role)}.txt"
    text = text[:MAX_CHARS].strip()
    if not text or dest.exists():
        return False
    atomic_write_text(dest, text + "\n")
    return True


def _this_runs(root: Path, into: Path, manifest: Path) -> list:
    """Stage the description of each tracker row whose report this run wrote,
    scored at or above APPLY_MIN_SCORE, and return those roles.

    "This run" is `run_artifact`'s manifest diff, read as the digest reads it,
    so an unreadable manifest means none. The description is the one the row's
    report was evaluated from: batch state names each job's report, and so its
    queue id. A lookup by URL would not do — several openings can share one
    careers page."""
    from pipeline import daily_digest, role_select
    from pipeline.app import data

    new = set(daily_digest.new_report_files(root, daily_digest.load_manifest(manifest, root)))
    if not new:
        _log("no new reports")
        return []
    jobs = load_state(root / BATCH_API_STATE).get("jobs", {})
    by_report = {job.get("report"): (jid, job.get("url", ""))
                 for jid, job in jobs.items() if isinstance(job, dict) and job.get("report")}

    strong = []
    for row in data.parse_applications(root / "data" / "applications.md"):
        score, job = row.get("score_value"), role_select.job_for_row(row)
        if job is None or job.report_path not in new or score is None or score < APPLY_MIN_SCORE:
            continue
        strong.append(job)
        jid, queued_url = by_report.get(job.report_path, ("", ""))
        # The row's link must name the posting the job read, or the text would
        # be kept as another posting's description.
        if not jid or posting_key(queued_url) != posting_key(job.url):
            _log(f"#{job.num}: no queued job matches its report and link")
            continue
        try:
            _put(into, job, read_text(jd_cache_path(root, jid)))
        except (OSError, ValueError) as exc:
            _log(f"#{job.num}: not staged ({type(exc).__name__}: {exc})")
    return strong


def _open_roles(root: Path) -> list:
    """The best OPEN_ROLES a kit is likely to be built for, in the order the daily
    applications take them. Only a job board's: a careers page several openings
    share does not say whose description was cached."""
    from pipeline import packets, role_select, state_sync

    rows = state_sync.board_rows(root / "data" / "applications.md")
    found = packets.candidates(rows, role_select.select(root, min_score=APPLY_MIN_SCORE))
    jobs = [job for _row, job in found if board_posting_key(job.url)]
    if len(jobs) > OPEN_ROLES:
        _log(f"{len(jobs) - OPEN_ROLES} more open role(s) left out: only the best {OPEN_ROLES} go along")
    return jobs[:OPEN_ROLES]


def _look_up(root: Path, into: Path, jobs: list) -> int:
    """Stage what employer_posting finds for the Indeed roles among `jobs`. It reads
    a description the queue no longer has, and keeps it in `root`'s kit."""
    from pipeline import employer_posting, search_config
    from pipeline.career_ops_map import areas

    asked = list({kit_files.kit_key(j.url, j.role): j for j in jobs if indeed_job_key(j.url)}.values())
    if not asked:
        return 0
    passes = [p for p in search_config.load_search_config().get("searches") or []
              if isinstance(p, dict)]
    employer_posting.find(root, asked, areas(passes))
    staged = 0
    for job in asked:
        key = kit_files.kit_key(job.url, job.role)
        kept = root / kit_files.KITS_DIR / key / kit_files.EMPLOYER_JSON
        if kept.is_file():
            atomic_write_text(into / JDS_DIR / f"{key}.json", kept.read_text(encoding="utf-8"))
            staged += 1
    return staged


def stage(root: Path, into: Path, manifest: Path) -> int:
    """Fill `into`/jds for this run's strong roles and the best open ones. Returns
    how many descriptions it holds. A part that fails leaves the ones before it."""
    from pipeline import cover_letters

    root, into = Path(root), Path(into)
    if not into.is_dir():
        _log(f"no artifact tree at {into}; nothing to add to it")
        return 0
    this_run = _this_runs(root, into, manifest)
    still_open, links = [], 0
    try:
        still_open = _open_roles(root)
    except Exception as exc:
        _log(f"the open roles were not read ({type(exc).__name__}: {exc})")
    try:
        links = _look_up(root, into, [*this_run, *still_open])
    except Exception as exc:
        _log(f"the employers' postings were not all looked up ({type(exc).__name__}: {exc})")
    for job in still_open:
        try:
            _put(into, job, cover_letters.jd_for_job(root, None, job, limit=None, fetch=False)[0])
        except (OSError, ValueError) as exc:
            _log(f"#{job.num}: not staged ({type(exc).__name__}: {exc})")
    staged = len(list((into / JDS_DIR).glob("*.txt")))
    _log(f"staged {staged} description(s) and {links} employer lookup(s), for this run's roles "
         f"at {APPLY_MIN_SCORE}+ and the best open ones")
    return staged


def save(artifact_dir: Path, career_ops: Path) -> int:
    """Keep each description a pulled artifact carries as its kit's jd.txt,
    where the kit has none, and each employer lookup over an older one. Returns
    how many descriptions were saved. Never raises for a file it cannot read or
    write: the pull it is part of matters more."""
    from pipeline import employer_posting

    source = Path(artifact_dir) / JDS_DIR
    if source.is_symlink() or not source.is_dir():
        return 0
    saved = links = 0
    try:
        files = sorted(source.iterdir())
    except OSError as exc:
        _log(f"could not read the artifact's descriptions ({exc})")
        return 0
    for path in files:
        # A kit key and nothing else names a file, so no name in an artifact
        # can put one anywhere but a kit folder.
        if (path.suffix not in (".txt", ".json") or not kit_files.KEY_RE.match(path.stem)
                or path.is_symlink() or not path.is_file()):
            continue
        try:
            if path.suffix == ".json":
                links += employer_posting.keep(career_ops, path.stem, path)
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read(MAX_CHARS)
            saved += kit_files.add_jd(career_ops, path.stem, text)
        except (OSError, ValueError) as exc:
            _log(f"could not keep {path.name} ({type(exc).__name__}: {exc})")
    if saved or links:
        _log(f"kept {saved} job description(s) and {links} employer lookup(s) from the daily run")
    return saved


def main(argv: list[str]) -> int:
    """Always 0: a description that could not be staged must never be why the
    day shows red, and the upload step runs whatever happens here."""
    ap = argparse.ArgumentParser(prog="python -m pipeline.artifact_jds")
    ap.add_argument("--root", type=Path, required=True, help="the career-ops directory")
    ap.add_argument("--manifest", type=Path, required=True,
                    help="the pre-run manifest `run_artifact snapshot` wrote")
    ap.add_argument("--into", type=Path, required=True,
                    help="the artifact tree `run_artifact stage` built")
    args = ap.parse_args(argv)
    try:
        stage(args.root, args.into, args.manifest)
    except Exception as exc:
        _log(f"could not stage descriptions ({type(exc).__name__}: {exc})")
    return 0


if __name__ == "__main__":
    line_buffer_stdout()

    raise SystemExit(main(sys.argv[1:]))
