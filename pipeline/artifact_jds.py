"""The job descriptions that ride the daily's artifact to a local copy (#299).

The daily's evaluations reach a local install as reports and tracker rows, while
the descriptions they were made from stay in the pipeline-state cache
(`batch/jds`). Without one, a kit, a cover letter or a second opinion is written
from the report alone, and only a LinkedIn posting can be read again.

Both ends live here so they cannot disagree on the layout,
`jds/<kit key>.txt`:

  stage   in the daily, after `run_artifact stage`: copy into the artifact tree
          the descriptions of THIS RUN's roles at or above APPLY_MIN_SCORE, and
          nothing else — `batch/jds` accumulates, so it is never uploaded as a
          directory (#129).
  save    on Refresh and Push: keep each as that kit's `jd.txt`, never over one
          already there.

The files are named by posting (`kit_files.kit_key`, 16 hex) rather than by
queue id, which is reused. A description is untrusted text from a posting: it is
only ever stored, and `save` takes nothing whose name is not a kit key.

    python -m pipeline.artifact_jds --root career-ops --manifest M --into DIR
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from pipeline import kit_files
from pipeline._batch_common import (
    APPLY_MIN_SCORE, BATCH_API_STATE, jd_cache_path, load_state, read_text,
)
from pipeline.screen import posting_key
from pipeline.stdio import line_buffer_stdout

# Under the artifact's root, beside data/ and reports/.
JDS_DIR = "jds"
# A name `save` accepts: a kit key and nothing else, so no name in an artifact
# can put a file anywhere but a kit folder.
_NAME_RE = re.compile(r"\A([0-9a-f]{16})\.txt\Z")
# The most of one description that is staged or kept. Far above any real
# posting; it bounds what one odd row can add to the artifact.
MAX_CHARS = 30_000


def _log(msg: str) -> None:
    print(f"[jds] {msg}")


def stage(root: Path, into: Path, manifest: Path) -> int:
    """Write `into`/jds/<key>.txt for each tracker row whose report this run
    wrote, scored at or above APPLY_MIN_SCORE, whose description is cached.
    Returns how many were written.

    "This run" is `run_artifact`'s manifest diff, read as the digest reads it,
    so an unreadable manifest means none. The description is the one the row's
    report was evaluated from: batch state names each job's report, and so its
    queue id. A lookup by URL would not do — several openings can share one
    careers page."""
    from pipeline import daily_digest
    from pipeline.app import data

    root, into = Path(root), Path(into)
    if not into.is_dir():
        _log(f"no artifact tree at {into}; nothing to add to it")
        return 0
    new = set(daily_digest.new_report_files(root, daily_digest.load_manifest(manifest, root)))
    if not new:
        _log("no new reports; no descriptions to stage")
        return 0
    jobs = load_state(root / BATCH_API_STATE).get("jobs", {})
    by_report = {job.get("report"): (jid, job.get("url", ""))
                 for jid, job in jobs.items() if isinstance(job, dict) and job.get("report")}

    staged = 0
    for row in data.parse_applications(root / "data" / "applications.md"):
        score, url = row.get("score_value"), row.get("posting_url", "")
        report = row.get("report_path", "")
        if report not in new or score is None or score < APPLY_MIN_SCORE or not url:
            continue
        jid, queued_url = by_report.get(report, ("", ""))
        # The row's link must name the posting the job read, or the text would
        # be kept as another posting's description.
        if not jid or posting_key(queued_url) != posting_key(url):
            _log(f"#{row.get('num')}: no queued job matches its report and link")
            continue
        try:
            text = read_text(jd_cache_path(root, jid))[:MAX_CHARS]
            if not text:
                continue
            dest = into / JDS_DIR / f"{kit_files.kit_key(url, row.get('role', ''))}.txt"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text + "\n", encoding="utf-8")
        except (OSError, ValueError) as exc:
            _log(f"#{row.get('num')}: not staged ({type(exc).__name__}: {exc})")
            continue
        staged += 1
    _log(f"staged {staged} description(s) of this run's roles at {APPLY_MIN_SCORE}+")
    return staged


def save(artifact_dir: Path, career_ops: Path) -> int:
    """Keep each description a pulled artifact carries as its kit's jd.txt,
    where the kit has none. Returns how many were saved. Never raises for a
    file it cannot read or write: the pull it is part of matters more."""
    source = Path(artifact_dir) / JDS_DIR
    if source.is_symlink() or not source.is_dir():
        return 0
    saved = 0
    try:
        files = sorted(source.iterdir())
    except OSError as exc:
        _log(f"could not read the artifact's descriptions ({exc})")
        return 0
    for path in files:
        m = _NAME_RE.match(path.name)
        if not m or path.is_symlink() or not path.is_file():
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read(MAX_CHARS)
            saved += kit_files.add_jd(career_ops, m.group(1), text)
        except (OSError, ValueError) as exc:
            _log(f"could not keep a description ({type(exc).__name__}: {exc})")
    if saved:
        _log(f"kept {saved} job description(s) from the daily run")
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
