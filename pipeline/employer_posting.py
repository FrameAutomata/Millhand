"""The employer's own posting of a role found on a job board, and whether it is
certainly the same job.

career-ops finds the candidates (employer_lookup.mjs runs its confirm-at-employer
on the employer's public job list, or follows the link an Indeed posting gives).
This module decides, and only ever says CONFIRMED when all of these hold:

- the title is the same, or one holds the other;
- the two descriptions share SAME_TEXT of their wording. Measured on 164 real
  pairs: the same job shared 0.90 and up, two jobs at one employer 0.88 at most,
  except two that had one text and different titles, which is why both are asked;
- they do not state two different requisition ids;
- it is not open only in another country, and when the employer lists the title
  several times, exactly one is somewhere the person searches.

The page a job board's own posting links to is the same job, wherever it is. Where that
says the job is (`place`), and whom its text offers it to (`offers`), are kept, and
countries.py marks a role that turns out to be for people in another country.

Anything else is said as what it is, and a person applies to it by hand. The answer
is kept in the posting's kit (employer.json) for FRESH_DAYS."""
from __future__ import annotations

import html
import json
import re
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from pipeline import countries, cover_letters, kit_files, places, screen
from pipeline._batch_common import atomic_write_text, extract_req_id
from pipeline.career_ops_map import _env

CONFIRMED = "confirmed"
UNSURE = "unsure"
CLOSED = "closed"
NOT_LISTED = "not listed"
NOT_FOUND = "not found"
NOT_CHECKED = "not checked"          # said, never saved
SAVED = {CONFIRMED, UNSURE, CLOSED, NOT_LISTED, NOT_FOUND}
MAX_LINK, MAX_REASON = 2000, 500     # of an answer that came from outside (keep)

SAME_TEXT = 0.89
MIN_WORDS = 80                       # a shorter text proves nothing either way
FRESH_DAYS = 3
LOOKUP_SECONDS = 240                 # the helper's own limit; it is killed a little after
READ_SECONDS = 180                   # for descriptions no kit holds yet
WORKERS = 8

HELPER = Path(__file__).with_name("employer_lookup.mjs")
_WHERE_WORDS = re.compile(r"\b(?:fully|remote|hybrid|on-?\s?site|in[- ]office|anywhere(?: in)?)\b", re.I)
_REMOTE = re.compile(r"\bremote\b", re.I)


@dataclass
class Posting:
    status: str
    url: str = ""                    # the employer's posting, for CONFIRMED only
    reason: str = ""
    maybe: str = ""                  # a link worth a look when it is not confirmed
    checked: str = ""
    place: str = ""                  # where the employer says the job its own link leads to is
    offers: str = ""                 # countries.offers of its text, when it has a place


# ── is it the same job? ──────────────────────────────────────────────────────

def _words(text: str) -> list[str]:
    text = re.sub(r"\\([^\w\s])", r"\1", html.unescape(text or ""))     # JobSpy's Markdown escapes
    return re.findall(r"[^\W_]+", text.casefold())


def shared_text(a: str, b: str) -> float | None:
    """How much of the shorter text's wording the other holds, 0 to 1. None when
    either is too short to say."""
    one, two = _words(a), _words(b)
    if min(len(one), len(two)) < MIN_WORDS:
        return None
    runs = [{tuple(w[i:i + 5]) for i in range(len(w) - 4)} for w in (one, two)]
    return len(runs[0] & runs[1]) / min(map(len, runs))


def same_title(a: str, b: str) -> bool:
    one, two = set(_words(a)), set(_words(b))
    return bool(one and two) and (one <= two or two <= one)


def _parts(location: str) -> list[str]:
    parts = (_WHERE_WORDS.sub(" ", p).strip(" -–—:,()/") for p in re.split(r"[;·•|]|\bor\b", location or ""))
    return [p for p in parts if p]


def abroad(location: str, areas) -> bool:
    """Is every place it names outside every country the person searches?"""
    parts = _parts(location)
    codes = {a.code for a in areas}
    said = {places.country_code(w) for p in parts for w in map(str.strip, p.split(",")) if len(w) > 2 or w in ("US", "UK")}
    return bool(parts and codes) and not said & codes and all(      # "US, Canada"
        places.centre("", code, 0).judge(p) == places.FAR for code in codes for p in parts)


def in_reach(location: str, areas) -> bool:
    remote, parts = bool(_REMOTE.search(location or "")), _parts(location)
    for area in areas:
        if area.remote and not remote:
            continue
        if any(area.centre.judge(p) == places.NEAR for p in parts) or (area.remote and not parts):
            return True
    return False


def _where(job: dict) -> dict:
    """A Posting's `place` and `offers`, for the job a link of the role's own leads to."""
    place = " ".join(str(job.get("location") or "").split())
    if not place or len(place) > countries.MOST or not place.isprintable():
        return {}
    return {"place": place, "offers": " ".join(sorted(countries.offers(job.get("text") or "")))}


def _only_abroad(job: dict, areas) -> bool:
    """Is a job that was found by its name for another country?"""
    where, codes = job.get("location") or "", {a.code for a in areas}
    return abroad(where, areas) or bool(countries.elsewhere(where, codes)) and not countries.open_to(countries.offers(job.get("text") or ""), codes)


def decide(title: str, jd: str, answer: dict, areas=()) -> Posting:
    """What one lookup's answer says about the role `title` with description `jd`."""
    if answer.get("error") or not answer.get("verdict"):
        return Posting(NOT_CHECKED, reason="The employer's site could not be checked this time.")
    verdict, jobs = answer["verdict"], answer.get("jobs") or []
    if verdict == "board_without_role":
        return Posting(NOT_LISTED, maybe=answer.get("board") or "", reason=(
            "The job list found under the employer's name does not have it. It may be closed or "
            "renamed, or the list may be another company's."))
    if verdict not in ("employer_url", "found") or not jobs:
        return Posting(NOT_FOUND, reason="The employer's own posting was not found.")
    first = jobs[0].get("url") or ""
    if answer.get("live") == "closed" or all(j.get("closed") for j in jobs):
        return Posting(CLOSED, maybe=first, reason="The employer's site says it is closed.")
    if verdict == "employer_url":
        return Posting(CONFIRMED, url=first, reason="The role was found on the employer's own site.", **_where(jobs[0]))

    def unsure(why: str, link: str = first) -> Posting:
        return Posting(UNSURE, maybe=link, reason=why)

    if answer.get("match") not in ("origin", "exact"):
        return unsure("The employer lists a job with a similar title, not the same one.")
    titled = [j for j in jobs if not j.get("title") or same_title(title, j["title"])]
    if not titled:
        return unsure("The posting's link leads to a job with another title.")
    shares = [(shared_text(jd, j.get("text") or ""), j) for j in titled]
    if all(s is None for s, _ in shares):
        return unsure("The two descriptions could not be compared.")
    same = [j for s, j in shares if s is not None and s >= SAME_TEXT]
    # One whose text was not read may be the same job too.
    several = len(same) + sum(s is None for s, _ in shares) > 1
    if not same:
        return unsure("The employer's description differs from the one that was scored.")
    req = extract_req_id(jd)
    same = [j for j in same if not (req and (theirs := extract_req_id(j["text"])) and theirs != req)]
    if not same:
        return unsure("The two postings state different requisition numbers.")
    home = same if answer["match"] == "origin" else [j for j in same if not _only_abroad(j, areas)]
    if not home:
        return unsure("The employer lists it for another country.", same[0]["url"])
    if several:
        home = [j for j in home if in_reach(j.get("location") or "", areas)]
        if len(home) != 1:
            return unsure(f"The employer lists this title {len(titled)} times, and it isn't clear which is yours.")
    return Posting(CONFIRMED, url=home[0]["url"],
                   reason="Same title and description on the employer's own site.", **(_where(home[0]) if answer["match"] == "origin" else {}))


# ── what is kept ─────────────────────────────────────────────────────────────

def _read(path: Path, now: datetime | None = None) -> tuple[Posting, timedelta] | None:
    """(the answer in a file, its age), or None."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        later = {"place", "offers"}              # which an older answer doesn't have
        kept = Posting(**{k: str(raw.get(k, "") if k in later else raw[k]) for k in Posting.__dataclass_fields__})
        return kept, (now or datetime.now(timezone.utc)) - datetime.fromisoformat(kept.checked)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def saved(career_ops, job, *, days: float | None = None, now: datetime | None = None) -> Posting | None:
    """The answer kept for this role, or None. `days` leaves out an older one."""
    found = _read(kit_files.kit_dir(career_ops, job.url, job.role) / kit_files.EMPLOYER_JSON, now)
    if found is None:
        return None
    kept, age = found
    return None if days is not None and not timedelta(0) <= age < timedelta(days=days) else kept


def _save(career_ops, job, posting: Posting) -> None:
    folder = kit_files.kit_dir(career_ops, job.url, job.role)
    atomic_write_text(folder / kit_files.EMPLOYER_JSON, json.dumps(asdict(posting), indent=2) + "\n")


def _web_link(link: str) -> bool:
    try:
        parts = urlsplit(link)
        return parts.scheme in ("http", "https") and bool(parts.hostname) and len(link) <= MAX_LINK
    except ValueError:
        return False


def keep(career_ops, key: str, path: Path) -> bool:
    """Keep the answer in `path`, which the cloud daily found, as that of the kit
    `key` names, unless the kit has one as new. The file came from outside: anything
    but a dated answer this module could have saved, holding web links alone, is not
    kept. ValueError for anything that is not a kit key."""
    if not kit_files.KEY_RE.match(key):
        raise ValueError("not a kit key")
    now = datetime.now(timezone.utc)
    found = _read(path, now)
    if found is None:
        return False
    posting, age = found
    if (posting.status not in SAVED or age < timedelta(0) or len(posting.reason) > MAX_REASON
            or len(posting.place) > countries.MOST or not posting.place.isprintable() or not re.fullmatch(r"(?:(?:\*|[A-Z]{2})(?: |$)){0,300}", posting.offers)
            or not all(_web_link(u) for u in (posting.url, posting.maybe) if u)
            or bool(posting.url) != (posting.status == CONFIRMED)):
        return False
    dest = Path(career_ops) / kit_files.KITS_DIR / key / kit_files.EMPLOYER_JSON
    ours = _read(dest, now)
    if ours is not None and timedelta(0) <= ours[1] <= age:
        return False
    atomic_write_text(dest, json.dumps(asdict(posting), indent=2) + "\n")
    return True


# ── looking ──────────────────────────────────────────────────────────────────

def _employer_links(jobs) -> tuple[dict[str, str], str]:
    """({role link: employer link}, why some are missing). A request at a time, so that
    one Indeed refuses costs its own roles their links and nobody else's."""
    urls = [j.url for j in jobs if screen._indeed_key(j.url)]
    links, missing = {}, ""
    for i in range(0, len(urls), screen._INDEED_BATCH_SIZE):
        try:
            links.update(screen.fetch_indeed_employer_links(urls[i:i + screen._INDEED_BATCH_SIZE]))
        except ImportError:
            return {}, "this server has no jobspy"
        except Exception as exc:                 # requests' own errors among them
            missing = f"Indeed did not answer ({type(exc).__name__})"
    return links, missing


def _ask(career_ops: Path, jobs, links: dict[str, str]) -> dict[int, dict]:
    """career-ops' answer per job, by its place in `jobs`. None for one it did not reach."""
    postings = [{"id": i, "url": j.url, "company": html.unescape(j.company),
                 "title": html.unescape(j.role), "origin": links.get(j.url, "")}
                for i, j in enumerate(jobs)]
    with tempfile.TemporaryDirectory(prefix="millhand-employer-") as tmp:
        (Path(tmp) / "data").mkdir()
        try:
            run = subprocess.run(
                ["node", str(HELPER), str(career_ops), str(WORKERS), str(LOOKUP_SECONDS * 1000)],
                input=json.dumps(postings), capture_output=True, text=True, encoding="utf-8",
                errors="replace", env=_env(Path(tmp)), timeout=LOOKUP_SECONDS + 60)
            out, failed = run.stdout, run.returncode and run.stderr.strip()[-300:]
        except FileNotFoundError:
            out, failed = "", "Node.js is not installed"
        except subprocess.TimeoutExpired as exc:
            out, failed = exc.stdout or "", "it took too long"
            out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
    if failed:
        print(f"[employer] career-ops' lookup stopped: {failed}")
    answers = {}
    for line in out.splitlines():
        try:
            answer = json.loads(line)
            answers[int(answer["id"])] = answer
        except (ValueError, KeyError, TypeError):
            continue                              # a cut-off last line
    return answers


def find(career_ops, jobs, areas=(), *, force: bool = False, fetch: bool = True,
         public_only: bool = False) -> dict[str, Posting]:
    """{role number: Posting} for each of `jobs` (role_select.ApplyJob), from the kits
    where a recent answer is kept, and otherwise looked up and kept. `fetch` False reads
    only the descriptions already saved; `public_only` fetches one through net_guard, as a
    hosted board must."""
    career_ops = Path(career_ops)
    found = {} if force else {j.num: p for j in jobs if (p := saved(career_ops, j, days=FRESH_DAYS))}
    todo = [j for j in jobs if j.num not in found]
    if not todo:
        return found
    links, no_links = _employer_links(todo)
    if no_links:
        print(f"[employer] {len(links)} employer link(s) for the Indeed roles: {no_links}")
    answers = _ask(career_ops, todo, links)
    stop = time.monotonic() + READ_SECONDS
    for i, job in enumerate(todo):
        answer = answers.get(i) or {}
        jd = _description(career_ops, job, fetch=fetch and time.monotonic() < stop, public_only=public_only)
        posting = decide(html.unescape(job.role), jd, answer, areas)
        posting.checked = datetime.now(timezone.utc).isoformat(timespec="seconds")
        found[job.num] = posting
        # Not kept when our own side of it is what was missing: the next run asks again.
        missing = (not jd and answer.get("verdict") == "found") or (
            no_links and job.url not in links and screen._indeed_key(job.url) and posting.status != CONFIRMED)
        if posting.status != NOT_CHECKED and not missing:
            _save(career_ops, job, posting)
    return found


def _description(career_ops: Path, job, *, fetch: bool, public_only: bool = False) -> str:
    """The description the role was scored from. One that had to be fetched is kept in
    the kit, so LinkedIn is asked for it once."""
    text, source = cover_letters.jd_for_job(career_ops, None, job, limit=None, fetch=fetch, public_only=public_only)
    if text and source == cover_letters.JD_FETCHED:
        kit_files.save_jd(career_ops, job.url, job.role, text)
    return text
