"""Once a day: get the best few roles ready to apply to by hand, and say so once.

    python -m pipeline.packets [--limit 5] [--no-send]

Takes the roles worth applying to (role_select: still Evaluated, above the
tailoring line, in reach, not an employer the person never applies to), best
first, and builds each one's apply kit until `--limit` of them are ready. A kit
that is still current costs nothing, so a day on which nobody applied builds
nothing new. Left out: a posting that has closed, a recruiter's posting that
names no employer (counted as waiting for the person's decision), and a third
role at one employer.

The list is `packets.json` under career-ops' output; the board marks those
roles (`flag`) and shows them on their own. The one Discord message says how
many are ready, with a link to the board. **It never names a company, a role or
a score**, and neither does anything printed here: what a build prints, which
does, goes to `packets.log` beside the list, on this machine only.

Runs where the board does, from a timer, or by hand. It spends the AI key the
board's own Build button does."""
from __future__ import annotations

import argparse
import contextlib
import html
import json
import os
import traceback
from collections import Counter
from datetime import datetime
from pathlib import Path

from pipeline import apply_kit, daily_digest, hosted, kit_files, role_select, screen, state_sync
from pipeline._batch_common import atomic_write_text, env_int, identity_key
from pipeline.stdio import line_buffer_stdout

ROOT = Path(__file__).resolve().parent.parent
PACKETS_JSON = Path("output") / "packets.json"
PACKETS_LOG = Path("output") / "packets.log"

LIMIT_ENV = "PACKETS_LIMIT"
WEBHOOK_ENV = "PACKETS_DISCORD_WEBHOOK"
BOARD_URL_ENV = "PACKETS_BOARD_URL"
DEFAULT_LIMIT = 5
PER_EMPLOYER = 2             # ready or already applied to
MAX_FAILURES = 3             # in a row: the AI is down, and the next role would fail too

READY, ASK = "ready", "ask"
# A role in one of these is not one the person has applied to.
_NOT_APPLIED = {"Evaluated", "Discarded", "SKIP"}


def _log(text: str) -> None:
    print(f"[packets] {text}")


# ── which roles ──────────────────────────────────────────────────────────────

def candidates(rows: list[dict], jobs: list) -> list[tuple[dict, object]]:
    """(row, job) for each of `jobs` in reach, best score first and the newest
    evaluation first among equals; one per kit."""
    by_num = {str(r.get("num", "")): r for r in rows}
    out, seen = [], set()
    for job in jobs:
        row, key = by_num.get(job.num), kit_files.kit_key(job.url, job.role)
        if row is not None and not job.area and key not in seen:
            seen.add(key)
            out.append((row, job))
    out.sort(key=lambda pair: str(pair[0].get("date") or ""), reverse=True)
    out.sort(key=lambda pair: -pair[1].score)
    return out


def _names(company: str, role: str) -> tuple[str, str]:
    """An employer and a title as compared here. Some boards hand a name over
    still written as HTML ("Smith &amp; Co"), which is the same employer."""
    return identity_key(html.unescape(company or "")), identity_key(html.unescape(role or ""))


def _closed(co: Path, job) -> bool:
    """Whether the posting is certainly gone: the employer's own site said so, or the
    job board does now. Anything unsure is open."""
    if apply_kit._employer(co, job).get("closed"):
        return True
    if screen.indeed_job_key(job.url):
        if not screen.indeed_liveness_available():
            return False                     # a hosted board leaves these to the daily's re-check
    elif not screen.linkedin_guest_jd_url(job.url):
        return False
    return any(result == "expired" for _job, result, *_ in
               screen.classify_liveness_each([job], lambda j: j.url, max_workers=1))


# ── the day's run ────────────────────────────────────────────────────────────

def _load(co: Path) -> dict:
    try:
        saved = json.loads((co / PACKETS_JSON).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def gather(co: Path, root: Path, *, limit: int, owner: bool) -> dict:
    """Get up to `limit` kits ready and record them. {"ready", "ask": kit keys,
    "new": how many were not ready last time, "closed", "failed": counts}."""
    rows = state_sync.board_rows(co / "data" / "applications.md")
    jobs = role_select.select(co, min_score=apply_kit.tailor_line())
    applied = [_names(r.get("company", ""), r.get("role", "")) for r in rows
               if r.get("status_canonical") not in _NOT_APPLIED]
    taken, openings = Counter(employer for employer, _ in applied), set(applied)
    before = set(_load(co).get(READY) or [])
    ready: list[str] = []
    ask: list[str] = []
    closed = failed = in_a_row = 0
    for row, job in candidates(rows, jobs):
        if len(ready) >= limit or in_a_row >= MAX_FAILURES:
            break
        key, names = kit_files.kit_key(job.url, job.role), _names(job.company, job.role)
        employer = names[0]
        if taken[employer] >= PER_EMPLOYER or names in openings:     # one posted twice is one job
            continue
        try:
            print(f"── {job.company} — {job.role} ({key})")
            if apply_kit._ask_first(co, job):
                ask.append(key)
                continue
            if _closed(co, job):
                closed += 1
                continue
            if apply_kit.would_spend(co, row):
                apply_kit.build(co, root, row, hosted=owner, public_only=owner,
                                spend=lambda *paid: print("[spend] feature=packets", *paid))
                if apply_kit._ask_first(co, job):        # its description is known only now
                    ask.append(key)
                    continue
                if apply_kit._employer(co, job).get("closed"):
                    closed += 1
                    continue
            done = not apply_kit.would_spend(co, row)
        except Exception:
            traceback.print_exc()
            done = False
        if done:
            ready.append(key)
            taken[employer] += 1
            openings.add(names)
            in_a_row = 0
        else:
            failed += 1
            in_a_row += 1
    atomic_write_text(co / PACKETS_JSON, json.dumps(
        {"made_at": datetime.now().isoformat(timespec="seconds"), READY: ready, ASK: ask}, indent=1) + "\n")
    return {READY: ready, ASK: ask, "new": len(set(ready) - before), "closed": closed, "failed": failed}


def flag(career_ops, rows: list[dict]) -> None:
    """Set `packet` on each row: "ready", "ask" (find out who the employer is first)
    or "". Only a role still Evaluated has one, so one marked Applied or
    skipped leaves the list at once."""
    saved = _load(Path(career_ops))
    kinds = {key: kind for kind in (ASK, READY) for key in saved.get(kind) or [] if isinstance(key, str)}
    for row in rows:
        row["packet"] = ""
        if not kinds or row.get("status_canonical") != "Evaluated":
            continue
        job = role_select.job_for_row(row)
        if job is not None:
            row["packet"] = kinds.get(kit_files.kit_key(job.url, job.role), "")


# ── the one message ──────────────────────────────────────────────────────────

def message(found: dict, board_url: str) -> str:
    """What is sent, or "" when there is nothing to say. Counts and a link, no names."""
    ready, new, ask = len(found[READY]), found["new"], len(found[ASK])
    lines = []
    if ready:
        fresh = "" if new == ready else f", {new} of them new" if new else ", none of them new"
        lines.append(f"{ready} application{'s are' if ready != 1 else ' is'} ready to send{fresh}.")
    elif found["failed"]:
        lines.append("Today's applications couldn't be prepared. The log on your server says why.")
    if ask:
        lines.append(f"{ask} role{'s need' if ask != 1 else ' needs'} a decision from you first.")
    if lines and board_url:
        lines.append(f"{board_url.rstrip('/')}/#ready")
    return "\n".join(lines)


def send(text: str, webhook: str, *, urlopen=None) -> bool:
    import urllib.request
    webhook = (webhook or "").strip()
    if not webhook.lower().startswith("https://"):
        _log(f"nothing sent: {WEBHOOK_ENV} is " + ("not an https:// link" if webhook else "not set"))
        return False
    return daily_digest._post(webhook, {"content": text, "allowed_mentions": {"parse": []}}, None,
                              urlopen or urllib.request.urlopen)


def run(co: Path, root: Path, *, limit: int, owner: bool, notify: bool = True, urlopen=None) -> int:
    from pipeline.app import features
    gap = features.first_blocker(features.kit_gaps(co, hosted=owner))
    if gap:
        _log(gap.message)
        found = {READY: [], ASK: [], "new": 0, "closed": 0, "failed": 1}
    else:
        path = co / PACKETS_LOG
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", buffering=1) as log, \
                contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            found = gather(co, root, limit=limit, owner=owner)
        _log(f"{len(found[READY])} ready ({found['new']} new), {len(found[ASK])} to decide on, "
             f"{found['closed']} closed, {found['failed']} failed; details in {path}")
    text = message(found, (os.environ.get(BOARD_URL_ENV) or "").strip())
    if text and notify:
        send(text, os.environ.get(WEBHOOK_ENV, ""), urlopen=urlopen)
    return 1 if found["failed"] and not found[READY] else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pipeline.packets", description=__doc__.splitlines()[0])
    ap.add_argument("--limit", type=int, default=None,
                    help=f"how many to have ready (env {LIMIT_ENV}, default {DEFAULT_LIMIT})")
    ap.add_argument("--no-send", action="store_true", help="build the packets and send no message")
    args = ap.parse_args(argv)
    hosted.load_board_dotenv(ROOT)
    limit = env_int(LIMIT_ENV, DEFAULT_LIMIT) if args.limit is None else args.limit
    return run(hosted.career_ops_dir(ROOT), ROOT, limit=max(1, limit), owner=hosted.owner_mode(),
               notify=not args.no_send)


if __name__ == "__main__":
    line_buffer_stdout()
    raise SystemExit(main())
