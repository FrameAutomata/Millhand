"""The career-ops Map as a third source of jobs, beside LinkedIn and Indeed.

The Map is career-ops' index of postings on employers' own hiring pages. It is
off until someone turns it on (`career_ops_map: enabled: true` in the search
config, a box in the Setup wizard), because using it sends the search to
career-ops' server: the job titles, one country and a date. Never the résumé,
the city or anything else about the person.

career-ops asks that only its own scanner talk to that server, so this runs
`node scan.mjs` over a throwaway folder and reads the file it leaves. Four
things a job board does for a search and the Map does not are done here:

  place    The Map takes a country and nothing finer. Each posting's town is
           measured against the pass's own location and distance
           (pipeline.places). career-ops' own location filter matches words, and
           on a real search dropped 85 US jobs written like "Greenville, NC".
  date     The Map returns what is new to IT, which may be months old, so the
           employer's posting date decides (`max_age_days`).
  crowding One hospital group was all 150 results of a real nursing search. At
           most `per_company` jobs per employer are passed on in a run, and the
           rest wait for later runs.
  reading  The Map has no descriptions. The screen stage gets each one from the
           employer's page with career-ops' `fetch-jd.mjs` (`classify_each`),
           and a job whose description cannot be read is never evaluated: bridge
           leaves it out (`is_unread`).

The Map only ever returns what is new since the last scan, so a job left waiting
would not come back by itself. `STATE` holds those jobs and where the last scan
stopped. It sits in career-ops/batch/jds because that folder is already in the
cloud's state cache, and adding a path to that cache would orphan the history of
every copy (tests/test_workflow_artifacts.py).

Nothing here stops a scrape: whatever goes wrong is one line in the log."""

import csv
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from pipeline import places
from pipeline._batch_common import atomic_write_text, identity_key, node_env
from pipeline.remote_signal import compile_alternation, describe_dropped

KEY = "career_ops_map"           # the search config's section, and the rows' `site`
SITE = KEY
STATE = "batch/jds/career-ops-map.json"

PER_COMPANY = 5
MIN_AGE_DAYS = 7                 # the Map runs a few days behind the employers
MAX_OFFERS = 3                   # runs a job is passed on before it is given up on
POOL_DAYS = 14                   # how long a job with no posting date may wait
MAX_TITLES = 24                  # what career-ops sends in one scan
DEFAULT_MILES = 50               # JobSpy's own default for a pass with no distance
DEFAULT_RESULTS = 50

SCAN_TIMEOUT = 300
READ_TIMEOUT = 45
READ_WORKERS = 4

_TRUE = {"true", "yes", "on", "1"}
_REMOTE = re.compile(r"\bremote\b", re.I)
_LOG_LIMIT = 10

# career-ops reads a country out of a name only when the name means one country
# code to it. These mean two, so it is given another name for the same place.
_COUNTRY_AS = {"US": "United States", "GB": "Great Britain", "DE": "Deutschland",
               "FR": "Francia", "NL": "Netherlands"}


class MapUnavailable(Exception):
    """Why the Map could not be searched, in words for the log."""


def _log(message: str) -> None:
    print(f"[map] {message}")


# ── Settings ─────────────────────────────────────────────────────────────────

def _section(cfg) -> dict:
    section = cfg.get(KEY) if isinstance(cfg, dict) else None
    return section if isinstance(section, dict) else {}


def enabled(cfg) -> bool:
    """On only when the config says so plainly. Anything else is off, a value
    that cannot be read included, since on sends something to a server."""
    value = _section(cfg).get("enabled")
    return value is True or str(value).strip().lower() in _TRUE


def _per_company(cfg) -> int:
    try:
        return max(1, int(_section(cfg).get("per_company", PER_COMPANY)))
    except (TypeError, ValueError):
        return PER_COMPANY


def is_map_row(row) -> bool:
    return (row.get("site") or "") == SITE


def is_unread(row) -> bool:
    """A Map job still without its description, which must not be evaluated."""
    return is_map_row(row) and not (row.get("description") or "").strip()


def titles(cfg: dict, passes: list[dict]) -> list[str]:
    """The job titles to search for: `filter.target_titles`, else the passes' own
    search terms. One that contains another is dropped, because the shorter one
    already finds it."""
    wanted = (cfg.get("filter") or {}).get("target_titles") or [
        term for p in passes for term in p.get("search_terms") or []]
    keyed = {}
    for title in wanted:
        title = " ".join(str(title).split())
        if title:
            keyed.setdefault(title.lower(), title)
    return [title for low, title in keyed.items()
            if not any(other != low and re.search(rf"(?<!\w){re.escape(other)}(?!\w)", low)
                       for other in keyed)]


def max_age_days(passes: list[dict]) -> int:
    """How old a posting may be: the longest "how recent" of the passes, and never
    under MIN_AGE_DAYS. A one-day search suits a board that lists a job within the
    hour; the Map would have almost nothing to show for it."""
    hours = [p["hours_old"] for p in passes if isinstance(p.get("hours_old"), (int, float))]
    return max(MIN_AGE_DAYS, -(-int(max(hours, default=0)) // 24))


# ── Where each pass looks ────────────────────────────────────────────────────

@dataclass(frozen=True)
class Area:
    code: str
    centre: places.Centre
    remote: bool
    label: str

    def takes(self, card: dict) -> str:
        """places' verdict on one job for this pass."""
        parts = [p for p in (card["location"] or "").split(";") if p.strip()]
        verdicts = [self.centre.judge(p) for p in parts]
        if self.remote:
            if not card["remote"]:
                return places.FAR
            return places.FAR if parts and set(verdicts) == {places.FAR} else places.NEAR
        for verdict in (places.NEAR, places.IN_STATE, places.FAR):
            if verdict in verdicts:
                return verdict
        return places.UNKNOWN


def areas(passes: list[dict]) -> list[Area]:
    """One Area per pass that searches a place. An Easy Apply pass is left out:
    it asks for a board's one-click form, which an employer's page is not."""
    out = []
    for p in passes:
        if p.get("easy_apply"):
            continue
        name = str(p.get("name") or p.get("location") or "pass")
        code = places.country_code(str(p.get("country_indeed") or "USA"))
        if code is None:
            _log(f"pass {name!r} names no single country "
                 f"({p.get('country_indeed')!r}), so the Map is not searched for it")
            continue
        remote = p.get("is_remote") is True
        where = "" if remote else str(p.get("location") or "")
        miles = p.get("distance")
        centre = places.centre(where, code, DEFAULT_MILES if miles is None else float(miles))
        if not centre.placed:
            _log(f"pass {name!r}: {where!r} is not a town, state or country I know, so "
                 "only Map jobs that name it are used. \"City, ST\" works best.")
        out.append(Area(code, centre, remote, where or places.country_name(code)))
    return out


# ── Running career-ops ───────────────────────────────────────────────────────

def _env(root: Path | None = None) -> dict[str, str]:
    """No credentials (node_env), and none of the person's own career-ops
    settings, which would point the scan at their real files. The one kept is
    theirs to set where all traffic goes through a proxy."""
    keep = "CAREER_OPS_TRUST_PROXY_EGRESS"
    env = {k: v for k, v in node_env().items()
           if not k.upper().startswith("CAREER_OPS_") or k.upper() == keep}
    if root is not None:
        env["CAREER_OPS_ROOT"] = str(root)
    return env


def _portals(wanted: list[str], code: str) -> dict:
    """The scan's settings. `allow` naming one country is what makes career-ops
    narrow the search to it. `block` naming the same one then turns every posting
    away, which is deliberate: career-ops merges an employer's same-titled
    postings into the first one's link before saving them, but records each one it
    turns away with its own link and town. Those are what `_scan` reads."""
    name = _COUNTRY_AS.get(code, places.country_name(code))
    return {
        "index": "on",
        "index_per_company": 100_000,       # the limit is ours, after the place check
        "title_filter": {"positive": wanted},
        "location_filter": {
            "allow": [name],
            "block": sorted({name, places.country_name(code), code}),
            "strict": True, "remote_title_fallback": False},
        "tracked_companies": [], "job_boards": [],
    }


def _scan(career_ops: Path, wanted: list[str], code: str, index: dict) -> tuple[list[dict], dict]:
    """(jobs, where the scan got to) for one country."""
    with tempfile.TemporaryDirectory(prefix="millhand-map-") as tmp:
        root = Path(tmp)
        (root / "data").mkdir()
        (root / "portals.yml").write_text(json.dumps(_portals(wanted, code)), encoding="utf-8")
        progress = root / "data" / ".career-ops-index.json"
        if index:
            progress.write_text(json.dumps(index), encoding="utf-8")
        try:
            done = subprocess.run(
                ["node", "scan.mjs", "--json", "--quiet"], cwd=str(career_ops), env=_env(root),
                stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                errors="replace", timeout=SCAN_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise MapUnavailable(f"it did not answer within {SCAN_TIMEOUT // 60} minutes")
        try:
            outcome = json.loads(done.stdout)["index"]
            state = outcome["state"]
        except (ValueError, KeyError, TypeError):
            said = (done.stderr or done.stdout or "").strip().splitlines()
            raise MapUnavailable(f"career-ops' scanner failed: {said[-1][:300] if said else done.returncode}")
        if state == "unavailable":
            raise MapUnavailable(str(outcome.get("reason") or "no reason given")[:300])
        if state == "partial":
            _log(f"only part of the search was read ({outcome.get('reason') or 'no reason given'}); "
                 "the next run carries on from there")
        return _read_cards(root / "data" / "scan-history.tsv", code), _json(progress)


def _read_cards(path: Path, code: str) -> list[dict]:
    if not path.exists():
        return []
    cards = []
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE):
            url = (row.get("url") or "").strip()
            if row.get("status") not in ("added", "skipped_location") or not url.startswith("http"):
                continue
            location = (row.get("location") or "").strip()
            cards.append({
                "url": url,
                "title": (row.get("title") or "").strip(),
                "company": (row.get("company") or "").strip(),
                "location": location,
                "posted": (row.get("posted_at") or "").strip()[:10],
                "remote": row.get("work_mode") == "remote" or bool(_REMOTE.search(location)),
                "country": code,
            })
    return [c for c in cards if c["title"] and c["company"]]


def _json(path: Path) -> dict:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


# ── What is kept between runs ────────────────────────────────────────────────

def load(career_ops: Path) -> dict:
    """{"index": {country: ...}, "pool": {url: job}, "last": {...}}, empty when
    there is no file or it cannot be read."""
    state = _json(career_ops / STATE)
    return {k: state[k] if isinstance(state.get(k), dict) else {} for k in ("index", "pool", "last")}


def save(career_ops: Path, state: dict) -> None:
    atomic_write_text(career_ops / STATE, json.dumps(state, ensure_ascii=False, indent=0))


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        return None


# ── The search ───────────────────────────────────────────────────────────────

def search(cfg: dict, passes: list[dict], career_ops: Path | None, found: list[dict],
           *, today: date | None = None) -> list[dict]:
    """The Map's jobs for these passes, as jobs.csv rows. [] when it is off.

    `found` is what LinkedIn and Indeed returned this run. It decides which jobs
    count as the Map's own, and those go first."""
    if not enabled(cfg):
        return []
    try:
        return _search(cfg, passes, career_ops, found, today or date.today())
    except MapUnavailable as exc:
        _log(f"not searched: {exc}")
    except Exception as exc:                # a third source never costs the other two
        _log(f"not searched: {type(exc).__name__}: {exc}")
    return []


def _search(cfg, passes, career_ops, found, today) -> list[dict]:
    if career_ops is None or not (career_ops / "scan.mjs").exists():
        raise MapUnavailable(f"career-ops is not at {career_ops}. Run ./setup.sh")
    if not (career_ops / "lib" / "career-ops-index.mjs").exists():
        raise MapUnavailable("your career-ops is older than the Map. Update it with: "
                             "cd career-ops && git pull && npm install --ignore-scripts")
    if shutil.which("node") is None:
        raise MapUnavailable("Node.js is not installed")
    where = areas(passes)
    if not where:
        return []
    wanted = titles(cfg, passes)
    if not wanted:
        raise MapUnavailable("the search config names no job titles")
    if len(wanted) > MAX_TITLES:
        _log(f"searching the first {MAX_TITLES} of {len(wanted)} titles, which is all one "
             f"scan sends. Left out: {', '.join(wanted[MAX_TITLES:])}")
        wanted = wanted[:MAX_TITLES]

    state = load(career_ops)
    read = _read_new(career_ops, state, where, wanted, today)
    offered, only_here = _choose(cfg, passes, career_ops, state, where, found, today)
    state["last"] = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     "read": read, "offered": len(offered), "only_here": only_here}
    save(career_ops, state)
    return offered


def _read_new(career_ops, state, where, wanted, today) -> int:
    """Scan each country once and add what fits to the pool. Returns how many
    postings were read. A country that fails keeps its place for the next run."""
    read = 0
    for code in dict.fromkeys(a.code for a in where):
        here = [a for a in where if a.code == code]
        # New places start the country's search over, or a town added today would
        # only ever see jobs posted from today on.
        shape = sorted([a.label, a.centre.miles, a.remote] for a in here)
        saved = state["index"].get(code) or {}
        index = saved.get("progress") or {} if saved.get("areas") == shape else {}
        _log(f"searching the career-ops Map in {places.country_name(code)} for "
             f"{', '.join(wanted)} (only the titles, the country and a date are sent)")
        try:
            cards, progress = _scan(career_ops, wanted, code, index)
        except MapUnavailable as exc:
            _log(f"{places.country_name(code)} not searched this time: {exc}")
            continue
        state["index"][code] = {"areas": shape, "progress": progress}
        unfinished = sum("cursor" in s for s in (progress.get("searches") or {}).values()
                         if isinstance(s, dict))
        if unfinished:
            _log(f"{unfinished} of the title searches had more results than one run reads; "
                 "the next run carries on from there")
        read += len(cards)
        verdicts, unplaced = Counter(), []
        for card in cards:
            taken = [a.takes(card) for a in here]
            verdict = next((v for v in (places.NEAR, places.IN_STATE, places.FAR) if v in taken),
                           places.UNKNOWN)
            verdicts[verdict] += 1
            if verdict in (places.NEAR, places.IN_STATE):
                state["pool"].setdefault(card["url"], {**card, "read": today.isoformat(), "offers": 0})
            elif verdict == places.UNKNOWN:
                unplaced.append(card)
        _log(f"read {len(cards)} posting(s): {verdicts[places.NEAR] + verdicts[places.IN_STATE]} "
             f"where you search, {verdicts[places.FAR]} elsewhere, {len(unplaced)} with no "
             "place I could read")
        _name(unplaced)
    return read


def _name(cards: list[dict]) -> None:
    for card in cards[:_LOG_LIMIT]:
        _log(f"  {describe_dropped(card)} · {card['url']}")
    if len(cards) > _LOG_LIMIT:
        _log(f"  … and {len(cards) - _LOG_LIMIT} more")


def _role(company: str, title: str) -> tuple[str, str]:
    return identity_key(company), identity_key(title)


def _choose(cfg, passes, career_ops, state, where, found, today) -> tuple[list[dict], int]:
    """(rows, how many of them neither board returned), taken from the pool."""
    from pipeline.bridge import load_seen     # bridge imports this module
    seen_urls, seen_roles = load_seen(career_ops)
    on_boards = {_role(str(r.get("company") or ""), str(r.get("title") or "")) for r in found}
    known = on_boards | {_role(*role.split("::", 1)) for role in seen_roles if "::" in role}
    avoid = compile_alternation((cfg.get("filter") or {}).get("negative_titles"))
    oldest = today - timedelta(days=max_age_days(passes))

    pool, given_up, old, avoided = {}, [], 0, 0
    for url, card in state["pool"].items():
        posted, read = _day(card.get("posted")), _day(card.get("read"))
        if url in seen_urls:
            continue
        if card["offers"] >= MAX_OFFERS:
            if card.get("unread"):
                given_up.append(card)
        elif posted < oldest if posted else (read or today) < today - timedelta(days=POOL_DAYS):
            old += 1
        elif avoid and avoid.search(card["title"].lower()):
            avoided += 1
        else:
            pool[url] = card
    state["pool"] = pool
    if old or avoided:
        _log(f"left out {old} posted before {oldest.isoformat()} and {avoided} with a title you avoid")
    if given_up:
        _log(f"gave up on {len(given_up)} job(s) whose description could not be read in "
             f"{MAX_OFFERS} runs. Open them yourself if they look right:")
        _name(given_up)

    fits = []
    for card in pool.values():
        near = [a for a in where if a.code == card["country"]
                and a.takes(card) in (places.NEAR, places.IN_STATE)]
        if near:
            fits.append((card, all(a.remote for a in near)))
    fits.sort(key=lambda f: f[0]["posted"], reverse=True)
    fits.sort(key=lambda f: (_role(f[0]["company"], f[0]["title"]) in known, f[0]["offers"]))

    limit = _per_company(cfg)
    room = sum(int(p.get("results_wanted") or DEFAULT_RESULTS)
               for p in passes if not p.get("easy_apply"))
    rows, waiting, per_company = [], Counter(), Counter()
    only_here = 0
    for card, remote_only in fits:
        company = identity_key(card["company"])
        if per_company[company] >= limit or len(rows) >= room:
            waiting[card["company"]] += 1
            continue
        per_company[company] += 1
        card["offers"] += 1
        only_here += _role(card["company"], card["title"]) not in known
        rows.append({
            "site": SITE, "job_url": card["url"], "title": card["title"],
            "company": card["company"], "location": card["location"],
            "date_posted": card["posted"], "is_remote": card["remote"], "description": "",
            "easy_apply": False, "remote_pass": remote_only,
        })
    _log(f"using {len(rows)} job(s), {only_here} of them not among LinkedIn's or Indeed's "
         "results or on your board")
    if waiting:
        most = ", ".join(f"{name} {n}" for name, n in waiting.most_common(5))
        _log(f"{sum(waiting.values())} more wait for the next runs (at most {limit} per "
             f"employer each run): {most}")
    return rows, only_here


# ── Reading the descriptions ─────────────────────────────────────────────────

# isolved's job pages name themselves with a ".html" that the Map's links lack, and
# career-ops' reader takes that for another job's page and reads nothing.
_ISOLVED = re.compile(r"(https://[\w-]+\.(?:isolvedhire|applicantpro)\.com/jobs/\d+)/?", re.I)


def _page_url(url: str) -> str:
    """The address to read a job at. The job keeps the Map's own link."""
    isolved = _ISOLVED.fullmatch(url)
    return f"{isolved[1]}.html" if isolved else url


def _read(url: str, career_ops: Path) -> tuple[str, str, str]:
    """(result, reason, description), in the words screen's own checks use."""
    from pipeline.screen import _MAX_DESCRIPTION_CHARS, _MIN_CONTENT_CHARS
    try:
        done = subprocess.run(
            ["node", "fetch-jd.mjs", _page_url(url), "--visible"], cwd=str(career_ops), env=_env(),
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            timeout=READ_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "throttled", f"the employer's page could not be read ({type(exc).__name__})", ""
    text = (done.stdout or "").strip()
    if done.returncode == 3:
        return "expired", text.removeprefix("CLOSED_POSTING").strip() or "closed", ""
    if done.returncode == 0 and len(text) >= _MIN_CONTENT_CHARS:
        return "active", "", text[:_MAX_DESCRIPTION_CHARS]
    if done.returncode == 4:
        return "throttled", "the link opens a list of jobs, not this one", ""
    return "throttled", "no description on the employer's page", ""


def classify_each(jobs: list[dict], career_ops: Path | None):
    """screen's `classify_liveness_each` for Map jobs: yields (job, result,
    reason, "") with the description already on the job. Which ones could not be
    read is kept, so a job given up on is named."""
    if not jobs:
        return
    if career_ops is None:
        for job in jobs:
            yield job, "throttled", "no career-ops folder to read it with", ""
        return
    results = {}
    with ThreadPoolExecutor(max_workers=READ_WORKERS) as threads:
        futures = {threads.submit(_read, job["job_url"], career_ops): job for job in jobs}
        for future in as_completed(futures):
            job = futures[future]
            result, reason, text = future.result()
            results[job["job_url"]] = result
            if text:
                job["description"] = text
            yield job, result, reason, ""
    count = Counter(results.values())
    _log(f"read {count['active']} of {len(jobs)} description(s) from employers' pages; "
         f"{count['expired']} closed, {count['throttled']} could not be read")
    state = load(career_ops)
    for url, result in results.items():
        if url in state["pool"]:
            state["pool"][url]["unread"] = result == "throttled"
    state["last"]["described"] = count["active"]
    save(career_ops, state)


def summary(career_ops: Path, run_started_at: float | None) -> str:
    """One line for the digest about the run that started then, or ""."""
    last = load(career_ops)["last"]
    try:
        if run_started_at is None or datetime.fromisoformat(last["at"]).timestamp() < run_started_at:
            return ""
        line = (f"career-ops Map: {last['offered']} jobs, {last['only_here']} not on LinkedIn, "
                "Indeed or your board")
        if "described" in last:
            line += f"; {last['described']} had a description that could be read"
        return line
    except (KeyError, TypeError, ValueError):
        return ""
