"""What a hosted board needs done to its own checkout: `python -m pipeline.hosted
<command>`.

A household runs the web UI on a home server, one process per person (a
"board"), each from a checkout of its own. The homelab's systemd units run these
commands from inside that checkout under the board's own DynamicUser identity,
because root never runs code from a person's checkout: whatever this does, it
does with exactly the rights the board already has. Python rather than another
shell wrapper, because the wrappers are slated for deletion (#211) and logic in
them would go with them.

  provision  career-ops at the career-ops.ref pin, laid over the career-ops/ a
             Refresh already filled, and the two npm installs the AI features
             need. The board unit runs it before every start, and the nightly
             update restarts a board whose checkout moved, so a pin bump or a
             lockfile change re-provisions on its own; a start with nothing
             changed costs one `git rev-parse`.
  check      which features this board can offer (the AI ones, ▶ Run now and
             the re-check), and for each one it
             cannot, why and who can fix it (pipeline/app/features.py), read
             against the .env the board takes (load_board_dotenv); --strict
             fails only on what the admin has to fix.
  pack       a candidate's setup files from a laptop clone, as a gzip tar on
             stdout. A board's checkout has none of them, and the GitHub
             secrets the cloud gets them from cannot be read back. The
             self-identification answers #227 removes never travel: profile.yml
             is scrubbed first, as every pipeline run scrubs it, and the
             wizard's saved answers are packed without them.
  seed       that tar, read from stdin into the board's checkout, staged
             whole before any of the board's files is replaced.

Standard library only, plus pipeline modules that are themselves standard
library only: provision and check are what put a missing dependency right or
name it, so neither may need one to start.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zlib
from pathlib import Path, PurePosixPath

from pipeline import _batch_common
from pipeline._batch_common import atomic_write_text, node_env
from pipeline.search_config import LOCAL_SEARCH_CONFIG
from pipeline.stdio import line_buffer_stdout

ROOT = Path(__file__).resolve().parent.parent

REF_FILE = "career-ops.ref"
# What provision last installed. A record, not the decision: HEAD and whether
# each node_modules exists are read every time, so a stamp that survived a wiped
# node_modules, or a checkout moved by hand, cannot talk provision out of work.
STATE_FILE = Path(".ui-cache") / "provisioned.json"

# The shape tests/test_career_ops_source.py reads career-ops.ref with. The daily
# SOURCES that file, so a value with a space, a quote or a `$` in it means
# something other than what is written, and a line that is not an assignment is
# a command. Here it is read, never evaluated.
_REF_ASSIGN_RE = re.compile(r"^([A-Z][A-Z0-9_]*)=(\S*)$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

_GIT_TIMEOUT = 300
_NPM_TIMEOUT = 900

# What leaves a laptop to seed a board, as repo-relative paths: the files a
# candidate's setup writes and the AI features read. One allowlist for both
# ends, since pack reads nothing else and seed writes nothing else, so `.env`
# (provider keys and laptop paths) and config/search.local.yml (local-only by
# design) can never travel: nothing names them. tests/test_hosted.py holds the
# list to onboard.SECRET_FILES (whatever the cloud gets, a board gets too) and
# each name to the module that owns it.
SEED_FILES = (
    "career-ops/cv.md",
    "career-ops/config/profile.yml",
    "career-ops/modes/_profile.md",
    "career-ops/article-digest.md",
    "career-ops/config/tailoring.md",
    "config/search.yml",
    "output/handoff/PROFILE.md",
    "output/handoff/.profile-seed.sha256",
    ".ui-cache/onboarding.json",
)
SEED_DIRS = ("resumes",)
# Inside SEED_DIRS but never packed or seeded: the PDF rendered from a Markdown
# résumé, which every handoff build and wizard Save regenerates from the source
# beside it, and offers to a form only while its recorded source hash matches.
SEED_EXCLUDED_DIRS = ("resumes/rendered",)
# The handoff folder's place in the archive. A board uses the default folder,
# while a laptop may keep it anywhere (HANDOFF_OUT_DIR), so pack reads the two
# files from wherever that is and names them as if it were the default.
HANDOFF_SEED_DIR = "output/handoff"
# The sources of onboard.REQUIRED_SECRETS: what every configured copy has. An
# archive holding none of them is no setup at all.
REQUIRED_SOURCES = (
    "config/search.yml",
    "resumes/resume.txt",
    "career-ops/cv.md",
    "career-ops/config/profile.yml",
)
# The two seed files that can hold self-identification answers (#227), which
# never leave the laptop: since #227 they do not reach career-ops/ at all, and
# on a board nothing would ever remove them — no pipeline run starts there to
# scrub profile.yml, and nothing opens the wizard to clean its saved answers.
PROFILE_YML_SEED = "career-ops/config/profile.yml"
SIDECAR_SEED = ".ui-cache/onboarding.json"
# What the wizard's saved answers never hold: onboard.SECRET_FORM_FIELDS (the
# credentials) and onboard.RETIRED_FORM_FIELDS (the self-ID answers and the
# consent toggles beside them), which save_sidecar drops on the write and
# load_sidecar on the read. A copy, because onboard imports yaml and this
# module may not; tests/test_hosted.py holds it to the two sets.
SIDECAR_DROPPED_FIELDS = frozenset({
    "api_key", "digest_discord_webhook", "digest_smtp_pass",
    "eeo_gender", "eeo_race", "eeo_veteran", "eeo_disability",
    "data_processing_consent", "save_answers", "share_answers",
})


class HostedError(Exception):
    """A refusal, worded for whoever runs the server."""


# ── What a board takes from its .env ─────────────────────────────────────────
# The checkout's .env is the person's file: the Setup wizard writes it, and on
# an owner board (UI_REMOTE_OWNER) that wizard is reachable from the hosted
# page. So under owner mode .env may set only what that page may: the AI
# provider keys and the model choices. Nothing that changes what the server
# runs, fetches or writes — GH_BIN, SOFFICE_PATH, CAREER_OPS_PATH, RESUME_PATH,
# HANDOFF_OUT_DIR, GEMINI_LIMITS_FILE, every *_BASE_URL, SEARCH_CONFIG,
# NODE_OPTIONS, BATCH_CLI, AGENT_MODEL, OLLAMA_* — and nothing not listed. That
# is defence in depth, not the boundary: the board runs its checkout's own code,
# which the person controls through their repo; the route gate and the unit's
# sandbox are the boundary. Without owner mode .env loads whole, as it always
# has. One rule, read here by the server at import, by `check` and by
# `_setting`, so `millhand-check` reports what the board actually uses. The
# provision unit carries no registry environment, so it never sees owner mode
# and reads a whole .env; the page cannot write the names it reads.
OWNER_ENV = "UI_REMOTE_OWNER"         # server.UI_REMOTE_OWNER_ENV, held to it by a test
# Beside the provider keys (batch_evaluate._PROVIDER_KEYS, read at call time):
# what save_local_config writes that the hosted page may set, and what the
# AI features read to pick a model.
OWNER_DOTENV_SETTINGS = (
    "BATCH_PROVIDER", "BATCH_MODEL", "TAILOR_PROVIDER", "TAILOR_MODEL", "COVER_MODEL",
    "GEMINI_FREE_TIER", "ANTHROPIC_EFFORT",
)


def owner_mode(env=None) -> bool:
    """Whether `env` (the process environment) names a remote owner. Asked
    before .env is loaded, so the answer is the deployment's: .env never sets
    the owner (server._undo_dotenv)."""
    env = os.environ if env is None else env
    return bool((env.get(OWNER_ENV) or "").strip())


def owner_dotenv_names() -> frozenset[str]:
    """Every name an owner board takes from its .env. The provider keys are
    the evaluator's own table, so a provider added there is a key a board can
    hold; imported here, not at module import, as nothing else in this module
    needs it."""
    from pipeline.batch_evaluate import _PROVIDER_KEYS
    return frozenset({*_PROVIDER_KEYS.values(), *OWNER_DOTENV_SETTINGS})


def board_dotenv(root: Path, env=None) -> tuple[dict[str, str], list[str]]:
    """(the .env values this board takes, the names it passes over), by the
    rule above. Under owner mode a value is read literally (no `${...}`), so
    a name it passes over cannot reach the process through one it takes.
    python-dotenv is optional, as it is to agent_cli: without it, nothing."""
    try:
        from dotenv import dotenv_values
    except ImportError:
        return {}, []
    path = root / ".env"
    if not owner_mode(env):
        return {k: v for k, v in dotenv_values(path).items() if v is not None}, []
    allowed = owner_dotenv_names()
    values = dotenv_values(path, interpolate=False)
    return ({k: v for k, v in values.items() if k in allowed and v is not None},
            sorted(k for k in values if k not in allowed))


def load_board_dotenv(root: Path) -> list[str]:
    """Load the checkout's .env into the process environment by the rule
    above, never over a name the environment already has; returns the names
    passed over, for ONE log line that names them and never their values.
    Without owner mode this is the load_dotenv(override=False) every entry
    point made before the rule existed, byte for byte."""
    if not owner_mode():
        try:
            from dotenv import load_dotenv
        except ImportError:
            return []
        load_dotenv(root / ".env", override=False)
        return []
    values, ignored = board_dotenv(root)
    for name, value in values.items():
        os.environ.setdefault(name, value)
    return ignored


# ── Where things are ─────────────────────────────────────────────────────────

def _setting(root: Path, name: str) -> str:
    """`name` as the board's own processes see it: the process environment,
    else the checkout's `.env` as the board takes it (board_dotenv). The
    server loads `.env` at import without overriding, so a CAREER_OPS_PATH or
    HANDOFF_OUT_DIR written there is the one the UI acts on — except on an
    owner board, which ignores both — and a provision or a pack that read it
    otherwise would work on a different folder."""
    if name in os.environ:
        return os.environ[name]
    return board_dotenv(root)[0].get(name) or ""


def career_ops_dir(root: Path) -> Path:
    """CAREER_OPS_PATH resolved as server._career_ops_local resolves it:
    absolute as given, relative under the checkout, default career-ops."""
    p = Path(_setting(root, "CAREER_OPS_PATH") or "career-ops")
    return p if p.is_absolute() else (root / p).resolve()


def handoff_dir(root: Path) -> Path:
    """handoff.default_out_dir's answer, read without importing handoff, which
    imports yaml. A relative value is taken under the checkout, where every
    entry point runs from."""
    raw = _setting(root, "HANDOFF_OUT_DIR").strip()
    if not raw:
        return root / HANDOFF_SEED_DIR
    p = Path(raw)
    return p if p.is_absolute() else root / p


# ── provision ────────────────────────────────────────────────────────────────

def read_ref(path: Path) -> dict[str, str]:
    """career-ops.ref's KEY=value lines, comments and blank lines skipped. Any
    other line refuses the whole file rather than being skipped: a line the
    daily would run as a command is not one to guess past."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HostedError(f"Could not read {path} ({exc.strerror or exc}); it says "
                          "which career-ops to install.") from None
    out: dict[str, str] = {}
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _REF_ASSIGN_RE.match(line)
        if not m:
            raise HostedError(f"{path.name} line {n} is not a plain KEY=value line, "
                              f"so nothing was installed: {line.strip()!r}")
        out[m.group(1)] = m.group(2)
    return out


def pinned_source(root: Path) -> tuple[str, str]:
    """(URL, commit) from career-ops.ref, refused unless both have the shape a
    bare fetch needs. https only: the unit carries no credentials, so an ssh
    remote fetches nothing, and plain http would let anyone on the path choose
    the code every merge runs. A full commit only: `git fetch <url> ""` fetches
    the default branch and exits 0, which is the one outcome the pin exists to
    prevent, and GitHub will not serve an abbreviated commit at all."""
    ref = read_ref(root / REF_FILE)
    url = ref.get("CAREER_OPS_URL", "")
    commit = ref.get("CAREER_OPS_COMMIT", "")
    if not url.startswith("https://"):
        raise HostedError(f"{REF_FILE} gives CAREER_OPS_URL={url!r}, which is not an "
                          "https:// URL, so career-ops was not installed.")
    if not _SHA_RE.match(commit):
        raise HostedError(f"{REF_FILE} gives CAREER_OPS_COMMIT={commit!r}, which is not "
                          "a full 40-character commit, so career-ops was not installed.")
    return url, commit.lower()


def _child_env() -> dict[str, str]:
    env = node_env()
    # Never wait on a credential prompt: career-ops and the npm registry are
    # public, the unit carries no token, and a prompt nobody can answer would
    # hang the board's start instead of failing it.
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _shown(argv: list[str]) -> str:
    return " ".join([Path(argv[0]).name, *argv[1:]])


def _run(argv: list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, cwd=cwd, env=_child_env(), capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        raise HostedError(f"`{_shown(argv)}` did not finish within "
                          f"{timeout // 60} minutes.") from None
    except OSError as exc:
        raise HostedError(f"Could not run `{_shown(argv)}` ({exc.strerror or exc}).") from None


def _output(r: subprocess.CompletedProcess, lines: int | None = None) -> str:
    text = (r.stderr or "").strip() or (r.stdout or "").strip() or f"exit {r.returncode}"
    return "\n".join(text.splitlines()[-lines:]) if lines else text


def _tools() -> dict[str, str]:
    found = {name: shutil.which(name) for name in ("git", "npm", "node")}
    missing = [name for name, path in found.items() if not path]
    if missing:
        raise HostedError("provision needs git, npm and node on PATH, and "
                          f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'} "
                          "not there.")
    return found


def _checkout_pin(git: str, career_ops: Path, url: str, commit: str) -> bool:
    """Put career-ops at `commit`, laid over whatever the folder already holds;
    True when it moved. Upstream tracks only `.gitkeep` in data/, reports/ and
    batch/tracker-additions/ and gitignores the user data there, so a checkout
    lands beside a Refresh's files rather than on them. Never forced: if git
    refuses, an untracked file would be overwritten, and a refusal is loud where
    a clobber is a quiet data loss."""
    career_ops.mkdir(parents=True, exist_ok=True)
    # career-ops/ sits inside the board's own Millhand checkout, gitignored, so
    # without a .git of its own every git command below would find and act on
    # the Millhand repository instead.
    if not (career_ops / ".git").exists():
        r = _run([git, "init", "-q"], career_ops, _GIT_TIMEOUT)
        if r.returncode != 0:
            raise HostedError(f"git init in {career_ops} failed:\n{_output(r)}")
    head = _run([git, "rev-parse", "HEAD"], career_ops, _GIT_TIMEOUT)
    if head.returncode == 0 and head.stdout.strip().lower() == commit:
        return False
    # The daily's own mechanism (daily-pipeline.yml, "Fetch career-ops at the
    # pinned commit"), held to career-ops.ref by tests/test_career_ops_source.py.
    r = _run([git, "fetch", "-q", "--depth", "1", "--no-tags", url, commit],
             career_ops, _GIT_TIMEOUT)
    if r.returncode != 0:
        raise HostedError(f"Could not fetch career-ops {commit[:7]} from {url}:\n{_output(r)}")
    r = _run([git, "checkout", "-q", "FETCH_HEAD"], career_ops, _GIT_TIMEOUT)
    if r.returncode != 0:
        raise HostedError(
            f"career-ops was left as it was: git would not check out {commit[:7]} over "
            f"what is in {career_ops}, and provision never forces it. Git said:\n"
            f"{_output(r)}\nMove the files it names aside, then provision again.")
    return True


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _npm(npm: str, label: str, args: list[str], cwd: Path, source: Path,
         key: str, state: dict) -> None:
    """Run npm in `cwd` unless its node_modules exists and `source` (what the
    install is computed from) is what the last install recorded."""
    try:
        digest = _sha256(source)
    except OSError:
        raise HostedError(f"{source} is missing, so `{label}` cannot run.") from None
    if (cwd / "node_modules").is_dir() and state.get(key) == digest:
        print(f"{label}: unchanged")
        return
    print(label)
    r = _run([npm, *args], cwd, _NPM_TIMEOUT)
    if r.returncode != 0:
        raise HostedError(f"`{label}` failed:\n{_output(r, 30)}")
    state[key] = digest


def _load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _save_state(path: Path, state: dict) -> None:
    # A stamp that cannot be written costs the next start a repeat of the npm
    # steps, not a board that will not start.
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(state, indent=2, sort_keys=True) + "\n")
    except OSError as exc:
        print(f"Could not record what was installed in {path} ({exc.strerror or exc}); "
              "the next provision will repeat the npm steps.", file=sys.stderr)


def provision(root: Path) -> int:
    try:
        url, commit = pinned_source(root)
        tools = _tools()
        career_ops = career_ops_dir(root)
        state_path = root / STATE_FILE
        state = _load_state(state_path)
        saved = dict(state)

        def record() -> None:
            nonlocal saved
            if state != saved:
                _save_state(state_path, state)
                saved = dict(state)

        moved = _checkout_pin(tools["git"], career_ops, url, commit)
        print(f"career-ops -> {commit[:7]}" if moved else f"career-ops already at {commit[:7]}")
        state["commit"] = commit
        record()
    except HostedError as exc:
        print(exc, file=sys.stderr)
        return 1
    # `ci` at the root: its package-lock.json is tracked, `npm install` may
    # rewrite it, and the nightly updater refuses a checkout whose tracked
    # files changed. career-ops ships no lockfile, so there it is `install`.
    # --ignore-scripts on both: career-ops' postinstall downloads a browser
    # nothing on a board launches, and no dependency here needs a script.
    # Independent of each other, and each recorded as it finishes: the root's
    # packages serve setup-profile.mjs alone, while career-ops' are what every
    # merge imports, so a root lockfile npm will not install must not cost the
    # board the install Add-Job needs, or leave it named as the reason.
    failed = False
    for label, args, cwd, source, key in (
            ("npm ci (root)", ["ci", "--ignore-scripts"], root,
             root / "package-lock.json", "root_lock_sha256"),
            ("npm install (career-ops)", ["install", "--ignore-scripts"], career_ops,
             career_ops / "package.json", "career_ops_package_sha256")):
        try:
            _npm(tools["npm"], label, args, cwd, source, key, state)
        except HostedError as exc:
            print(exc, file=sys.stderr)
            failed = True
        record()
    return 1 if failed else 0


# ── check ────────────────────────────────────────────────────────────────────

# Who fixes a gap, said to the admin, who is the one reading `check`: a gap the
# board's owner closes in the hosted ⚙ Setup is theirs, every other one yours.
_CHECK_WHO = {"you": "theirs to fix, in ⚙ Setup", "admin": "yours to fix"}


def _gap_fields(gap) -> tuple[str, str, str, str]:
    """(code, who, message, fix) of one `missing` entry: a dict in features'
    current shape, or a bare code as it once was."""
    if isinstance(gap, dict):
        return (str(gap.get("code", "")), str(gap.get("who", "admin")),
                str(gap.get("message", "")), str(gap.get("fix") or ""))
    return str(gap), "admin", "", ""


def _said(who: str, message: str, fix: str) -> str:
    """One gap as the admin reads it: an admin gap's own remedy, since its
    `message` is the person's and ends by telling them to ask the admin."""
    return fix if who == "admin" and fix else message


def check(root: Path, *, as_json: bool = False, strict: bool = False) -> int:
    # The server loads .env at import, provider keys included, so the readiness
    # the admin is shown has to be read against the same environment — loaded by
    # the same rule (load_board_dotenv). .env never names the owner, as the
    # server never lets it (server._undo_dotenv).
    owner = owner_mode()
    ignored = load_board_dotenv(root)
    if not owner and owner_mode():
        del os.environ[OWNER_ENV]
    if ignored:
        print(f"Owner mode: this board ignores {', '.join(ignored)} in its .env (it takes "
              "only AI keys and model choices from it).", file=sys.stderr)
    # import_module rather than `from pipeline.app import features`: the latter
    # prefers an attribute already set on the package to sys.modules.
    try:
        features = importlib.import_module("pipeline.app.features")
    except ImportError as exc:
        print(f"Could not check this board: pipeline/app/features.py would not load ({exc}).",
              file=sys.stderr)
        return 1
    report = features.report(career_ops_dir(root), hosted=True, root=root, for_admin=True)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        for name, feature in report.items():
            gaps = [_gap_fields(g) for g in feature.get("missing") or []]
            told = feature.get("message") or ""
            if not feature.get("available") and feature.get("limits") and not gaps:
                # A limit that is the whole feature: a board doesn't have it, by design.
                print(f"{name}: not on a board. {feature.get('fix') or told}")
            elif not feature.get("available"):
                why = (_said(str(feature.get("who", "admin")), told,
                             str(feature.get("fix") or ""))
                       or f"missing: {', '.join(c for c, _, _, _ in gaps) or 'unknown'}")
                who = _CHECK_WHO.get(feature.get("who"), _CHECK_WHO["admin"])
                print(f"{name}: not ready — {why} [{who}]")
            elif gaps:
                print(f"{name}: ready, with gaps")
            else:
                print(f"{name}: ready")
            limits = feature.get("limits") or []
            if "paste_only" in limits or feature.get("paste_only"):
                # The person's page already says links cannot be opened. A
                # limit, not a failure: the feature works without them.
                print("  - this server cannot open links, so a job description has to be "
                      "pasted (requests is not installed)")
            if "indeed" in limits:
                # By design on a board, which never scrapes: the re-check runs
                # without Indeed, and the daily run on GitHub checks those roles.
                print("  - Indeed roles are not checked here (python-jobspy is not installed, "
                      "as on every board); the daily run on GitHub checks them")
            if name == "application" and feature.get("available"):
                for line in importlib.import_module("pipeline.apply_form").leaves_to_them(root):
                    print(f"  - {line}")
            # Every gap on a line of its own, tagged, but the one the line above
            # already said, or any it already named by code.
            named = not feature.get("available") and not told
            for code, who, message, fix in gaps:
                if (message and message == told) or (named and not message):
                    continue
                print(f"  - {_said(who, message, fix) or code} "
                      f"[{_CHECK_WHO.get(who, _CHECK_WHO['admin'])}]")
    # Only the admin's gaps fail --strict: a gap the board's owner closes in
    # ⚙ Setup (their profile, their AI key) is theirs and no fault of the
    # server, and a limit (paste only, no Indeed) is a feature working as designed.
    if strict and any(who == "admin" for feature in report.values()
                      for _, who, _, _ in map(_gap_fields, feature.get("missing") or [])):
        return 1
    return 0


# ── pack and seed ────────────────────────────────────────────────────────────

def _parts(rel: str) -> tuple[str, ...]:
    return PurePosixPath(rel).parts


def _under(parts: tuple[str, ...], top: str) -> bool:
    top_parts = _parts(top)
    return len(parts) > len(top_parts) and parts[:len(top_parts)] == top_parts


def _excluded(parts: tuple[str, ...]) -> bool:
    return any(parts == _parts(d) or _under(parts, d) for d in SEED_EXCLUDED_DIRS)


def seed_allows_file(rel: str) -> bool:
    """Whether a seed may carry a file at repo-relative `rel`."""
    parts = _parts(rel)
    if _excluded(parts):
        return False
    return "/".join(parts) in SEED_FILES or any(_under(parts, d) for d in SEED_DIRS)


def _seed_allows_dir(parts: tuple[str, ...]) -> bool:
    if _excluded(parts):
        return False
    if not parts or any(parts == _parts(d) or _under(parts, d) for d in SEED_DIRS):
        return True
    # An ancestor of something allowed: what an ordinary tar lists first.
    top = "/".join(parts)
    return any(_under(_parts(entry), top) for entry in SEED_FILES + SEED_DIRS)


def _printable(name: str) -> str:
    # A member name is the archive's to choose, and the admin reads it in a
    # terminal.
    return name if name.isprintable() else repr(name)


def _pack_sources(root: Path) -> tuple[list[tuple[str, Path]], list[str]]:
    """(member name, file to read) for everything a seed carries, and what was
    passed over for not being a regular file. A file is packed as what it holds,
    so a symlinked file travels as its contents; a symlinked folder inside
    resumes/ is not descended, since it could lead anywhere."""
    found: list[tuple[str, Path]] = []
    skipped: list[str] = []
    handoff = handoff_dir(root)
    for rel in SEED_FILES:
        if rel.startswith(HANDOFF_SEED_DIR + "/"):
            src = handoff / rel[len(HANDOFF_SEED_DIR) + 1:]
        else:
            src = root / rel
        if src.is_file():
            found.append((rel, src))
        elif src.exists() or src.is_symlink():
            skipped.append(rel)
    for top in SEED_DIRS:
        base = root / top
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            here = Path(dirpath)
            rel_dir = here.relative_to(root).as_posix()
            keep = []
            for name in sorted(dirnames):
                rel = f"{rel_dir}/{name}"
                if _excluded(_parts(rel)):
                    continue
                if (here / name).is_symlink():
                    skipped.append(rel + "/")
                    continue
                keep.append(name)
            dirnames[:] = keep
            for name in sorted(filenames):
                rel = f"{rel_dir}/{name}"
                if (here / name).is_file():
                    found.append((rel, here / name))
                else:
                    skipped.append(rel)
    return sorted(found), skipped


def holds_self_id(raw: bytes) -> bool:
    """Whether a profile.yml, as `raw` bytes, still holds the
    `voluntary_disclosures:` section, commented out or not: the condition
    under which `_batch_common.scrub_profile_yml_file` rewrites the file or
    says to remove the section by hand, read the way it reads it — a file that
    is not UTF-8, or holds a NUL (UTF-16 or UTF-32), through `_loose_text`."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is None or "\x00" in text:
        text = _batch_common._loose_text(raw)
    return (_batch_common._redact_profile_yml_lines(text) != text
            or _batch_common._yaml_holds_section(text))


def sidecar_for_seed(raw: bytes) -> bytes | None:
    """The wizard's saved answers as `raw` bytes, without SIDECAR_DROPPED_FIELDS:
    unchanged when it holds none, else rewritten in save_sidecar's format. None
    when it is not a JSON object, which load_sidecar would not read either."""
    try:
        saved = json.loads(raw.decode("utf-8"))
    except ValueError:                  # bad JSON or bad UTF-8
        return None
    if not isinstance(saved, dict):
        return None
    kept = {k: v for k, v in saved.items() if k not in SIDECAR_DROPPED_FIELDS}
    if len(kept) == len(saved):
        return raw
    return json.dumps(kept, indent=2).encode("utf-8")


def _scrub_laptop_profile(root: Path) -> None:
    """Remove the self-ID section from the profile.yml pack is about to read,
    as every pipeline run and CLI-skill hand-out does (#227) — that is all it
    takes, and the rest of the file stays as the person left it. Its one line
    goes to stderr, since stdout may be the archive."""
    # scrub_profile_yml_file takes the checkout and edits its config/profile.yml,
    # which under root/career-ops is PROFILE_YML_SEED.
    with contextlib.redirect_stdout(sys.stderr):
        _batch_common.scrub_profile_yml_file(root / "career-ops")


def _archive(members: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel, data, mtime in members:
            # Built by hand rather than gettarinfo: a regular file at 0600 with
            # no owner, whatever the laptop's file was, so neither a link nor
            # the laptop's user name reaches the archive.
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            info.mode = 0o600
            info.mtime = mtime
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _write_private(path: Path, data: bytes) -> None:
    # The archive holds the CV, so it is owner-only from its first byte, and a
    # pack that fails part-way leaves no half archive behind.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def pack(root: Path, out: Path | None = None, stdout=None) -> int:
    if out is None and stdout is None and sys.stdout.isatty():
        print("pack writes a binary archive, so not to the terminal: redirect it "
              "(> seed.tgz) or name a file with --out.", file=sys.stderr)
        return 1
    unreadable: list[str] = []
    dropped = 0
    try:
        _scrub_laptop_profile(root)
        files, skipped = _pack_sources(root)
        present = {rel for rel, _ in files}
        if not present & set(REQUIRED_SOURCES):
            print(f"Nothing to pack: none of {', '.join(REQUIRED_SOURCES)} exists under "
                  f"{root}. Run setup on this machine first (the Setup wizard, or "
                  "node setup-profile.mjs).", file=sys.stderr)
            return 1
        members: list[tuple[str, bytes, int]] = []
        for rel, src in files:
            data = src.read_bytes()
            if rel == PROFILE_YML_SEED and holds_self_id(data):
                # The scrub could not remove it, and has said why above if it
                # could tell.
                print(f"Nothing packed: {rel} still holds the `voluntary_disclosures:` "
                      "section (self-identification answers), which never leaves this "
                      "machine (#227). Remove that section by hand, then pack again.",
                      file=sys.stderr)
                return 1
            if rel == SIDECAR_SEED:
                cleaned = sidecar_for_seed(data)
                if cleaned is None:
                    # Prefill only: a board without it loses nothing it could read.
                    unreadable.append(rel)
                    continue
                if cleaned is not data:
                    dropped = len(SIDECAR_DROPPED_FIELDS.intersection(json.loads(data)))
                data = cleaned
            members.append((rel, data, int(src.stat().st_mtime)))
        archive = _archive(members)
        if out is not None:
            _write_private(out, archive)
        else:
            sink = stdout if stdout is not None else sys.stdout.buffer
            sink.write(archive)
            sink.flush()
    except OSError as exc:
        print(f"Could not pack: {exc}", file=sys.stderr)
        return 1
    print(f"Packed {len(members)} files:", file=sys.stderr)
    for rel, _, _ in members:
        print(f"  {rel}", file=sys.stderr)
    if dropped:
        print(f"Left out of {SIDECAR_SEED}: {dropped} saved answer(s) the wizard no longer "
              "keeps (self-identification, consent toggles or credentials).", file=sys.stderr)
    if (root / LOCAL_SEARCH_CONFIG).exists():
        print(f"{LOCAL_SEARCH_CONFIG.as_posix()} stays on this machine. If never_apply or applications settings are in it, "
              "put them in config/search.yml too, or the board won't know them.", file=sys.stderr)
    missing = [rel for rel in REQUIRED_SOURCES if rel not in present]
    if missing:
        print(f"Not on this machine, so not packed: {', '.join(missing)}", file=sys.stderr)
    if skipped:
        print(f"Skipped, not regular files: {', '.join(skipped)}", file=sys.stderr)
    if unreadable:
        print(f"Skipped, not readable as the wizard's saved answers: {', '.join(unreadable)}",
              file=sys.stderr)
    return 0


def _board_problem(root: Path, rel: str, *, is_dir: bool) -> str | None:
    """Why what is already on the board is in the way of writing `rel`, or None.
    Asked before anything is written, because a file where a folder has to be,
    or a folder where the file goes, fails only once writing has begun."""
    parts = _parts(rel)
    target = root.joinpath(*parts)
    if not is_dir and os.path.isdir(target) and not os.path.islink(target):
        return "a folder on this board is where this file goes"
    folders = parts if is_dir else parts[:-1]
    for i in range(1, len(folders) + 1):
        if not _is_folder_or_absent(root.joinpath(*folders[:i])):
            return f"{'/'.join(folders[:i])} on this board is not a folder"
    return None


def _is_folder_or_absent(path: Path) -> bool:
    # isdir follows a link, as writing through it would; tarfile's filter
    # below is what refuses a link that leads out of the checkout.
    return not os.path.lexists(path) or os.path.isdir(path)


def _member_problem(member: tarfile.TarInfo, root: Path) -> tuple[str | None, str]:
    """(why the member may not be written, or None; its repo-relative name)."""
    name = member.name
    if not (member.isreg() or member.isdir()):
        return "a link or special file; a seed holds only regular files", name
    path = PurePosixPath(name)
    if name.startswith("/") or path.is_absolute():
        return "an absolute path", name
    if ".." in path.parts:
        return 'a path with a ".." in it', name
    rel = "/".join(path.parts)
    if "\x00" in rel:
        # Refused on the name, before anything is looked up on the board:
        # what a lookup does with a NUL is the platform's (posixpath raises
        # ValueError, Windows' realpath raises OSError or hands the name back,
        # by Python version), so only this answer is the same everywhere.
        return "a name this board cannot use", rel
    if member.isreg() and not seed_allows_file(rel):
        return "not one of the setup files a seed writes", rel
    if member.isdir() and not _seed_allows_dir(path.parts):
        return "not a folder a seed writes into", rel
    if rel:
        problem = _board_problem(root, rel, is_dir=member.isdir())
        if problem:
            return problem, rel
        # tarfile's own rules on top of ours. It also resolves what is already
        # on disk, so a folder here that is a link out of the checkout refuses
        # the archive now, before anything is written, not half-way through.
        # Resolving can fail on its own account (a link loop), and that is a
        # refusal too, not a traceback.
        judged = member.replace(name=rel, deep=False)
        parts = _parts(rel)
        if member.isreg() and os.path.islink(root.joinpath(*parts)):
            # A file on the board that is a link is replaced, never written
            # through (_stage writes beside it, then os.replace swaps the link
            # out), so where the link leads is nothing a seed writes to; only
            # the folder it sits in is. Judged on the link, a link to a data
            # folder was refused as a write outside the checkout that seed
            # would never make.
            judged = tarfile.TarInfo("/".join(parts[:-1]))
            judged.type = tarfile.DIRTYPE
        try:
            tarfile.data_filter(judged, str(root))
        except tarfile.FilterError as exc:
            return str(exc), rel
        except OSError as exc:
            return f"what is on this board there could not be checked ({exc.strerror or exc})", rel
        except ValueError:
            return "a name this board cannot use", rel
    return None, rel


def _content_problem(rel: str, data: bytes) -> str | None:
    """Why a seed file's contents may not be written, or None. pack never
    produces either case (it scrubs and filters), so this is an older pack's
    archive or one made by hand, and nothing on a board would ever remove what
    it carried (#227)."""
    if rel == PROFILE_YML_SEED and holds_self_id(data):
        return ("holds the `voluntary_disclosures:` section (self-identification "
                "answers), which a seed never writes (#227); pack again with this "
                "version, which removes it")
    if rel == SIDECAR_SEED:
        cleaned = sidecar_for_seed(data)
        if cleaned is None:
            return "not readable as the wizard's saved answers (a JSON object)"
        if cleaned is not data:
            return ("holds saved answers the wizard no longer keeps (self-identification, "
                    "consent toggles or credentials); pack again with this version, "
                    "which leaves them out")
    return None


def _layout_problems(files: list[str], dirs: list[str]) -> list[str]:
    """Members that cannot all exist at once: a path inside one the archive
    also holds as a file, or a name that is both a file and a folder."""
    file_set = set(files)
    problems = []
    for rel in [*files, *dict.fromkeys(dirs)]:
        parts = _parts(rel)
        for i in range(1, len(parts)):
            outer = "/".join(parts[:i])
            if outer in file_set:
                problems.append(f"  {_printable(rel)}: inside {_printable(outer)}, which "
                                "this archive also holds as a file")
                break
    for rel in dict.fromkeys(dirs):
        if rel in file_set:
            problems.append(f"  {_printable(rel)}: both a file and a folder in this archive")
    return problems


def _make_dirs(root: Path, target: Path, created: list[Path]) -> None:
    missing = []
    p = target
    while p != root and not os.path.lexists(p):
        missing.append(p)
        p = p.parent
    for d in reversed(missing):
        os.mkdir(d, 0o700)
        created.append(d)


def _discard(paths) -> None:
    for p in paths:
        try:
            os.unlink(p)
        except OSError:
            pass


def _stage(tar: tarfile.TarFile, root: Path, files: list[tuple[str, tarfile.TarInfo]],
           dirs: list[str]) -> list[tuple[Path, str]]:
    """Write every file to a temp file beside its target, owner-only from its
    first byte (mkstemp: 0600, O_EXCL, never through a link), and flushed to
    disk; [(temp, repo-relative name)]. Nothing of the board's is touched. On
    any failure every temp and every folder made here is removed again, and
    the error goes up."""
    created: list[Path] = []
    staged: list[tuple[Path, str]] = []
    try:
        for rel in dirs:
            _make_dirs(root, root / rel, created)
        for rel, member in files:
            target = root / rel
            _make_dirs(root, target.parent, created)
            fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".seed",
                                        dir=target.parent)
            staged.append((Path(name), rel))
            with os.fdopen(fd, "wb") as f:
                src = tar.extractfile(member)
                if src is None:
                    raise tarfile.ExtractError(f"{rel} could not be read from the archive")
                shutil.copyfileobj(src, f)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.utime(name, (member.mtime, member.mtime))
            except (OSError, OverflowError, ValueError):
                pass                    # tarfile ignores this too
    except BaseException:
        _discard(tmp for tmp, _ in staged)
        for d in reversed(created):
            try:
                os.rmdir(d)
            except OSError:
                pass
        raise
    return staged


def seed(root: Path, *, replace: bool = False, stdin=None) -> int:
    raw = (stdin if stdin is not None else sys.stdin.buffer).read()
    unreadable = (tarfile.TarError, EOFError, OSError, zlib.error)
    not_an_archive = ("Nothing was written: what came in is not a seed archive (make one "
                      "with `python -m pipeline.hosted pack > seed.tgz` on the laptop).")
    try:
        tar = tarfile.open(fileobj=io.BytesIO(raw), mode="r:*")
    except unreadable:
        print(not_an_archive, file=sys.stderr)
        return 1
    with tar:
        try:
            members = tar.getmembers()
        except unreadable:
            print(not_an_archive, file=sys.stderr)
            return 1
        files: list[tuple[str, tarfile.TarInfo]] = []
        dirs: list[str] = []
        problems: list[str] = []
        seen: set[str] = set()
        # Every member, and what is already on the board in its way, is judged
        # before anything is written; then every file is staged in a temp file
        # beside its target before any target is replaced. So a refusal, or a
        # failure while writing (a full disk, a quota), leaves the board as it
        # was. Only the final renames, one per file, can stop part-way, and the
        # message then names which landed.
        for member in members:
            problem, rel = _member_problem(member, root)
            if problem is None and member.isreg():
                if rel in seen:
                    problem = "in the archive twice"
                seen.add(rel)
            if problem is None and member.isreg() and rel in (PROFILE_YML_SEED, SIDECAR_SEED):
                try:
                    data = tar.extractfile(member).read()
                except unreadable:
                    print(not_an_archive, file=sys.stderr)
                    return 1
                problem = _content_problem(rel, data)
            if problem:
                problems.append(f"  {_printable(member.name)}: {problem}")
            elif member.isreg():
                files.append((rel, member))
            elif rel:
                dirs.append(rel)
        problems += _layout_problems([rel for rel, _ in files], dirs)
        if problems:
            print("Nothing was written: this archive cannot be seeded as it is.\n"
                  + "\n".join(problems), file=sys.stderr)
            return 1
        if not files:
            print("Nothing was written: the archive holds no files.", file=sys.stderr)
            return 1
        existing = [rel for rel, _ in files if os.path.lexists(root / rel)]
        if existing and not replace:
            print("Nothing was written: these are already on this board, and a seed "
                  "never overwrites a board's own files unless told to:\n"
                  + "\n".join(f"  {rel}" for rel in existing)
                  + "\nRun seed again with --replace to overwrite them.", file=sys.stderr)
            return 1
        try:
            staged = _stage(tar, root, files, dirs)
        except unreadable as exc:
            print(f"Nothing was written: seeding failed before any of this board's files "
                  f"was replaced ({exc}), and what it had staged was removed.",
                  file=sys.stderr)
            return 1
    written: list[str] = []
    try:
        for tmp, rel in staged:
            os.replace(tmp, root / rel)
            written.append(rel)
    except OSError as exc:
        _discard(tmp for tmp, _ in staged[len(written):])
        left = [rel for _, rel in staged[len(written):]]
        print(f"Seeding stopped part-way ({exc}). Every file had been staged whole, and "
              f"these landed before it stopped: {', '.join(written) or 'none'}. Not "
              f"written: {', '.join(left)}. Run the same seed again with --replace to "
              "finish.", file=sys.stderr)
        return 1
    print(f"Wrote {len(written)} files:")
    for rel in written:
        print(f"  {rel}")
    return 0


# ── CLI ──────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m pipeline.hosted",
        description="What a hosted board needs done to its own checkout.")
    sub = ap.add_subparsers(dest="command", required=True)

    def command(name: str, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, description=text)
        p.add_argument("--root", type=Path, default=ROOT,
                       help="the checkout to act on (default: this one)")
        return p

    command("provision", "install career-ops at the career-ops.ref pin and the npm "
                         "dependencies, where anything changed")
    c = command("check", "say which features this board can offer")
    c.add_argument("--json", action="store_true", help="print the readiness as JSON")
    c.add_argument("--strict", action="store_true",
                   help="exit 1 when the server lacks something only its admin can fix "
                        "(not for what the board's owner adds in Setup, nor a limit "
                        "such as paste only)")
    p = command("pack", "write this clone's setup files as a gzip tar, to stdout "
                        "(profile.yml's self-identification section is removed first)")
    p.add_argument("--out", type=Path, help="write the archive here instead")
    s = command("seed", "read a pack archive from stdin into this checkout")
    s.add_argument("--replace", action="store_true",
                   help="overwrite files the board already has")
    args = ap.parse_args(argv)

    root = args.root.resolve()
    if not root.is_dir():
        print(f"There is no checkout at {root}.", file=sys.stderr)
        return 1
    if args.command == "provision":
        return provision(root)
    if args.command == "check":
        return check(root, as_json=args.json, strict=args.strict)
    if args.command == "pack":
        return pack(root, out=args.out)
    return seed(root, replace=args.replace)


if __name__ == "__main__":
    line_buffer_stdout()
    sys.exit(main())
