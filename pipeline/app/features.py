"""What this board can do right now, and for each thing it cannot, what is
missing and who can fix it.

One answer with three readers: /api/capabilities (the page disables a control,
or answers its click, with the sentence), a route's pre-flight (Add-Job's, the
hosted Setup Save's, ▶ Run now's, the re-check's, an apply kit's and interview
prep's, and an application's: the route refuses with the same sentence before anything is spent,
started or written)
and `python -m pipeline.hosted check` (the admin's view of a board).
Asked separately, the page could offer what the route then refuses, which is
the failure this module exists to rule out.

A feature is a list of gaps, each one a small named check that returns what is
missing (`Gap`); `report` folds each list into the shape the readers share,
the convention every later feature copies:

  available  whether the feature runs (no gap that blocks it)
  missing    the gaps someone can fix, each {code, who, message, blocks};
             `who` is `you` (the person, in ⚙ Setup or on their machine) or
             `admin` (whoever runs the server). `hosted check --strict` fails
             on an admin gap only. `message` is the person's sentence, so an
             admin gap's ends by telling them to ask; what the admin does
             about it is its `fix`, which only the admin's reader is handed
             (`report(..., for_admin=True)`, which `hosted check` asks for).
  limits     what the feature does without — it works around it, and it never
             fails --strict: `indeed` (no jobspy, so the re-check leaves Indeed
             roles to the daily run) because a board never scrapes, and
             `paste_only` (no `requests`, so a description is pasted rather
             than read from its link) because Add-Job has said it that way
             since before `limits` existed; a board without `requests` still
             fails --strict, through the re-check's blocking `requests` gap.
             A part the board package ships whose absence only degrades a
             feature is not a limit but `missing`, with `blocks` False and a
             `fix`, so --strict names it (`resume_pdf`: no LibreOffice, so a
             kit comes without a tailored résumé)
  who, message  the first blocker's, which is what a person is told

Cheap and side-effect free, because the page asks on every load: no network, no
subprocess, no gh, nothing written. FastAPI-free, and nothing here pulls yaml or
a provider SDK at import (pipeline.handoff does both; pipeline.screen, asked
about Indeed, and pipeline.soffice, asked about LibreOffice, import only the
standard library and pipeline leaves), because `hosted check` must be able to
name a missing dependency without needing one to start. No check reads
GH_TOKEN: `millhand-check` runs without it, so the page and the check would
disagree, and a token's problems are said when gh answers (gh.access_problem).
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
from pathlib import Path
from typing import NamedTuple

from pipeline import agent_cli
from pipeline import batch_evaluate as be
from pipeline import form_runner, screen, soffice
from pipeline._batch_common import read_text
from pipeline.app import gh

# The codes `missing` carries. The page and `hosted check` read them; the route
# maps them to an HTTP status.
PROVIDER_KEY = "provider_key"
PROVIDER_SDK = "provider_sdk"
CANDIDATE_PROFILE = "candidate_profile"
REQUESTS = "requests"
JOBSPY = "jobspy"
NODE = "node"
CAREER_OPS_CHECKOUT = "career_ops_checkout"
CAREER_OPS_DEPS = "career_ops_deps"
GITHUB = "github"
SETUP_SCRIPT = "setup_script"
SETUP_DEPS = "setup_deps"
TAILOR_PROVIDER = "tailor_provider"
RESUME_PDF = "resume_pdf"
FORM_FILLER = "form_filler"
NEVER_APPLY = "never_apply"

YOU = "you"
ADMIN = "admin"

# The names `limits` reports a by-design limit under (Gap.limit).
PASTE_ONLY = "paste_only"
INDEED = "indeed"
NO_FORMS = "no_forms"

# Hosted, a gap is the admin's unless the person can close it themselves in the
# hosted ⚙ Setup: their own profile and their own AI key. Everything else needs
# the server — a package, Node.js, gh — and the person has no terminal, so every
# hosted sentence for it ends by saying who to ask, because a disabled button
# with no remedy leaves the person nothing to do.
_ASK = "Ask whoever runs this server"
# The admin's remedies (`Gap.fix`), each named by what the board package and
# `python -m pipeline.hosted` already provide.
_PROVISION = "run `python -m pipeline.hosted provision` in the board's checkout"
_BOARD_PACKAGE = "the board package (packages.<system>.board) carries it"
# Also what a hosted Add-Job is refused with when it brings no description to
# read instead (server._add_job_preflight), so the two say the same thing.
NO_LINKS = "This server can't open links yet — paste the job description instead."
# The hosted no-key sentence. A key saved to the copy's GitHub secrets earlier
# cannot be read back onto the board, so "add yours" alone reads as done.
NO_KEY_HOSTED = ("This board has no AI key yet. Add yours in ⚙ Setup (a key you saved to "
                 "GitHub before can't be read back, so type it again), or ask whoever runs "
                 "this server to set one.")


class Gap(NamedTuple):
    """One thing a feature is missing. `blocks` is False for a gap the feature
    works around (paste-only without `requests`) or that a local copy has always
    tolerated (the merge runs later). `fix` is an admin gap said to the admin:
    what is missing on the server and what to run or set — `message` is the
    person's, and printed to the admin it told the admin to ask the admin.
    `limit` names a gap that is the feature's limit by design, which `limits`
    reports instead of `missing`: a property of the gap and not of its code,
    since one package can be a limit for one feature (no `requests`: Add-Job
    is paste-only) and a blocker for another (no `requests`: no re-check)."""
    code: str
    who: str
    message: str
    blocks: bool = True
    fix: str = ""
    limit: str = ""


# ── the checks ───────────────────────────────────────────────────────────────

def _cli_gaps(provider: str, code: str, setting: str, *, hosted: bool) -> list[Gap]:
    """A provider that is an agent CLI on a person's own sign-in: never on a
    hosted board, installed there or not, and locally only where the CLI is."""
    cli = agent_cli.HEADLESS_PROVIDERS[provider]
    if hosted:
        return [Gap(code, ADMIN,
                    f"This server is set to use {cli.label}, which runs on one person's own "
                    f"sign-in and isn't used on a hosted board. {_ASK} to change it.",
                    fix=f"{setting} is {provider!r} — set an API provider in the board's "
                        "environment, or remove it.")]
    if not agent_cli.cli_available(cli):
        return [Gap(code, YOU,
                    f"{provider} is the chosen provider but `{cli.binary}` isn't installed "
                    f"here. Install {cli.label} ({cli.install_hint}), or pick another "
                    "provider in ⚙ Setup → Local settings.")]
    return []


def provider_gaps(*, hosted: bool) -> list[Gap]:
    """The evaluation provider: one is chosen, its key is set, its SDK imports.
    Read through batch_evaluate's own detection, which is what the evaluation
    then calls, so the answer here cannot name a different provider. Looked up
    on the module at call time, so a test can stand one in. Hosted, a missing
    key is the person's to add in ⚙ Setup; a provider this does not know is
    the server's configuration, so the admin's."""
    provider = be._detect_provider()
    if not provider:
        if hosted:
            return [Gap(PROVIDER_KEY, YOU, NO_KEY_HOSTED)]
        return [Gap(PROVIDER_KEY, YOU, "No LLM provider configured. Use ⚙ Setup → Local "
                                       "evaluation to pick one, or add an API key to .env.")]
    if provider not in be.PROVIDER_DEFAULTS:
        if hosted:
            return [Gap(PROVIDER_KEY, ADMIN,
                        f"This server has no AI provider set up yet. {_ASK} to add one.",
                        fix=f"BATCH_PROVIDER is {provider!r}, which isn't a provider this "
                            "knows — set one of "
                            f"{', '.join(sorted(be.PROVIDER_DEFAULTS))} in the board's "
                            "environment, or remove it.")]
        return [Gap(PROVIDER_KEY, YOU,
                    f"BATCH_PROVIDER is {provider!r}, which isn't a provider this knows. "
                    "Use ⚙ Setup → Local evaluation to pick one.")]
    if provider in agent_cli.HEADLESS_PROVIDERS:
        # PROVIDER_SDK: what is missing is software, and the résumé route words
        # its refusal from that code.
        return _cli_gaps(provider, PROVIDER_SDK, "BATCH_PROVIDER", hosted=hosted)
    if be._check_provider(provider):
        if hosted:
            return [Gap(PROVIDER_KEY, YOU, NO_KEY_HOSTED)]
        return [Gap(PROVIDER_KEY, YOU,
                    f"{provider} is the chosen provider but {be._PROVIDER_KEYS[provider]} "
                    "isn't set. Use ⚙ Setup → Local evaluation to add it, or add it to .env.")]
    module = be.provider_sdk_missing(provider)
    if module:
        if hosted:
            return [Gap(PROVIDER_SDK, ADMIN,
                        "This server is missing the software for its AI provider "
                        f"({module}). {_ASK}.",
                        fix=f"The Python package {module} ({provider}'s SDK) isn't "
                            f"installed — {_BOARD_PACKAGE}, as requirements-board.txt "
                            "does.")]
        return [Gap(PROVIDER_SDK, YOU,
                    f"{provider} needs the Python package {module}, which isn't installed "
                    "here. Run ./setup.sh again to install it.")]
    return []


def profile_gap(career_ops: Path, *, hosted: bool) -> Gap | None:
    """Whether the candidate's CV or profile is on disk — the check the
    evaluation prompt's builder makes (`server._load_eval_system_prompt`), and
    it asks here so the two cannot drift. A file that cannot be read counts as
    absent: the evaluation could not read it either. The person's to fix in
    either mode: ⚙ Setup writes it, on the hosted page too."""
    for rel in ("cv.md", "config/profile.yml"):
        try:
            if read_text(career_ops / rel):
                return None
        except (OSError, UnicodeDecodeError):
            continue
    if hosted:
        return Gap(CANDIDATE_PROFILE, YOU,
                   "Your profile isn't on this board yet. Finish ⚙ Setup to add it.")
    return Gap(CANDIDATE_PROFILE, YOU,
               "cv.md and profile.yml not found in career-ops. Complete the Setup wizard first.")


def link_gap(*, hosted: bool) -> Gap | None:
    """Whether the server can open a link at all. Without `requests` a pasted
    description still evaluates, so this makes a feature paste-only rather than
    unavailable (a limit)."""
    if _importable("requests"):
        return None
    if hosted:
        return Gap(REQUESTS, ADMIN, NO_LINKS, blocks=False, limit=PASTE_ONLY)
    return Gap(REQUESTS, YOU, "The Python package requests isn't installed, so links can't "
                              "be opened — paste the job description instead.", blocks=False,
               limit=PASTE_ONLY)


# What each merge prerequisite is, in the words a hosted refusal uses, and
# what the admin does about it.
_MERGE_NEEDS = {
    NODE: "Node.js isn't installed",
    CAREER_OPS_CHECKOUT: "career-ops isn't installed",
    CAREER_OPS_DEPS: "career-ops' packages aren't installed",
}
_NODE_FIX = f"node isn't on the board's PATH — {_BOARD_PACKAGE}."
_MERGE_FIXES = {
    NODE: _NODE_FIX,
    CAREER_OPS_CHECKOUT: f"career-ops/merge-tracker.mjs is missing — {_PROVISION}.",
    CAREER_OPS_DEPS: f"career-ops/node_modules is missing — {_PROVISION}.",
}


def merge_gaps(career_ops: Path, *, hosted: bool) -> list[Gap]:
    """Whether an evaluated role can reach the board: node on PATH, career-ops'
    merge-tracker.mjs, and the packages it imports. Hosted they block, because
    the evaluation would be paid for and then never appear. Locally they never
    have — the addition waits in tracker-additions for the next merge, and the
    terminal running the UI says why — so they are listed and do not block."""
    present = {
        NODE: bool(shutil.which("node")),
        CAREER_OPS_CHECKOUT: (career_ops / "merge-tracker.mjs").is_file(),
        CAREER_OPS_DEPS: (career_ops / "node_modules").is_dir(),
    }
    gaps = []
    for code, ok in present.items():
        if ok:
            continue
        if hosted:
            gaps.append(Gap(code, ADMIN, "This server can't add jobs to your board yet "
                                         f"({_MERGE_NEEDS[code]}). {_ASK}.",
                            fix=_MERGE_FIXES[code]))
        else:
            gaps.append(Gap(code, YOU, "An evaluated job waits in career-ops/batch/"
                                       "tracker-additions until it can be merged "
                                       f"({_MERGE_NEEDS[code]}).", blocks=False))
    return gaps


def github_gap(*, hosted: bool, doing: str) -> Gap | None:
    """Whether this server can reach the person's GitHub copy: gh on the path
    gh.py runs (GH_BIN, else PATH) and, hosted, JOB_SEARCH_REPO, since a board
    names its copy rather than reading a git remote (which would be a
    subprocess here). Never the token: `millhand-check` runs without GH_TOKEN,
    and what a token cannot do is said when gh answers (gh.access_problem).
    `doing` finishes "This server can't … yet" for the feature asking."""
    if not gh.available():
        if hosted:
            return Gap(GITHUB, ADMIN, f"This server can't {doing} yet (the GitHub CLI isn't "
                                      f"installed). {_ASK}.",
                       fix=f"gh isn't on the board's PATH (or GH_BIN) — {_BOARD_PACKAGE}.")
        return Gap(GITHUB, YOU, "The GitHub CLI (gh) isn't installed. Install it from "
                                "https://cli.github.com, then run `gh auth login`.")
    if hosted and not os.environ.get("JOB_SEARCH_REPO", "").strip():
        return Gap(GITHUB, ADMIN, f"This server can't {doing} yet (it doesn't know which "
                                  f"GitHub copy is yours). {_ASK}.",
                   fix="JOB_SEARCH_REPO isn't set — set it to the owner's copy "
                       "(owner/name) in the board's environment.")
    return None


def _package_names(root: Path) -> list[str]:
    """The packages the checkout's package.json depends on — what
    setup-profile.mjs imports (yaml, pdf-parse) — read from the file so a new
    dependency needs no edit here. Unreadable, the two it imports today."""
    try:
        deps = json.loads((root / "package.json").read_text(encoding="utf-8"))["dependencies"]
        return sorted(str(name) for name in deps)
    except (OSError, ValueError, KeyError, TypeError):
        return ["pdf-parse", "yaml"]


def setup_gaps(root: Path, *, hosted: bool) -> list[Gap]:
    """The Setup wizard's Save: node runs the checkout's setup-profile.mjs,
    which imports the root package.json's packages (the root `npm ci` hosted
    provision runs, apart from career-ops' own), and gh writes the copy's
    secrets and variables. Every one is the server's, so hosted every gap is
    the admin's; locally the person installs them."""
    def gap(code: str, hosted_why: str, local: str, fix: str) -> Gap:
        if hosted:
            return Gap(code, ADMIN, f"This server can't save your setup yet ({hosted_why}). "
                                    f"{_ASK}.", fix=fix)
        return Gap(code, YOU, local)

    gaps = []
    if not shutil.which("node"):
        gaps.append(gap(NODE, "Node.js isn't installed",
                        "Node.js isn't installed — install it (https://nodejs.org) to save "
                        "your setup.", _NODE_FIX))
    if not (root / "setup-profile.mjs").is_file():
        gaps.append(gap(SETUP_SCRIPT, "its checkout has no setup-profile.mjs",
                        "setup-profile.mjs is missing from this checkout — pull it again "
                        "from your copy.",
                        "setup-profile.mjs is missing from the board's checkout — pull the "
                        "checkout again."))
    missing = [n for n in _package_names(root) if not (root / "node_modules" / n).is_dir()]
    if missing:
        gaps.append(gap(SETUP_DEPS, "the setup generator's packages aren't installed: "
                                    f"{', '.join(missing)}",
                        f"The setup generator's packages aren't installed ({', '.join(missing)}) "
                        "— run ./setup.sh again.",
                        f"The checkout root's node_modules lacks {', '.join(missing)} — "
                        f"{_PROVISION} (its `npm ci` at the root installs them)."))
    github = github_gap(hosted=hosted, doing="save your setup")
    if github:
        gaps.append(github)
    return gaps


def _importable(module: str) -> bool:
    """find_spec, so the module is not imported to answer the question."""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


# ── the features ─────────────────────────────────────────────────────────────

def add_job_gaps(career_ops: Path, *, hosted: bool) -> list[Gap]:
    """Evaluate a job by link (Add-Job), in the order the route's pre-flight
    refuses: the provider, the profile, then whether the result can land."""
    gaps = provider_gaps(hosted=hosted)
    gaps += [g for g in (profile_gap(career_ops, hosted=hosted), link_gap(hosted=hosted)) if g]
    gaps += merge_gaps(career_ops, hosted=hosted)
    return gaps


def run_daily_gaps(*, hosted: bool) -> list[Gap]:
    """Start the copy's daily run on GitHub (▶ Run now): gh and, hosted, the
    copy it names. What the token may do is said when GitHub answers."""
    gap = github_gap(hosted=hosted, doing="start a search")
    return [gap] if gap else []


def recheck_gaps(*, hosted: bool) -> list[Gap]:
    """Re-check the evaluated roles' postings (🩺 Re-check): `requests` for
    every fetch. Without jobspy — never on a board, by design, since a board
    never scrapes — Indeed roles are left to the daily run in the cloud
    (screen.indeed_liveness_available, the answer the re-check itself
    reads), a limit rather than a gap: the LinkedIn half runs as before."""
    if not _importable("requests"):
        if hosted:
            return [Gap(REQUESTS, ADMIN, "This server can't check your roles yet (a package "
                                         f"it needs isn't installed). {_ASK}.",
                        fix=f"The Python package requests isn't installed — {_BOARD_PACKAGE}, "
                            "as requirements-board.txt does.")]
        return [Gap(REQUESTS, YOU, "The Python package requests isn't installed, so postings "
                                   "can't be checked. Run ./setup.sh again to install it.")]
    if not screen.indeed_liveness_available():
        return [Gap(JOBSPY, ADMIN if hosted else YOU,
                    "This server can't check Indeed roles; the daily run checks them.",
                    blocks=False, limit=INDEED)]
    return []


def tailor_provider_gaps(*, hosted: bool) -> list[Gap]:
    """The résumé's own provider, when TAILOR_PROVIDER names one: the tailor's
    caller resolves it ahead of the evaluation's (batch_evaluate.resolve_caller),
    so the evaluation's provider being ready says nothing about it. Known, its
    key set, its SDK importable. The owner sets it, and its key, in ⚙ Setup."""
    provider = os.environ.get("TAILOR_PROVIDER", "").strip().lower()
    if not provider or provider == (be._detect_provider() or "").lower():
        return []           # none of its own, or the evaluation's, which provider_gaps asks about
    if provider not in be.PROVIDER_DEFAULTS:
        unknown = f"TAILOR_PROVIDER is {provider!r}, which isn't a provider this knows"
        if hosted:
            return [Gap(TAILOR_PROVIDER, ADMIN,
                        f"This server's résumé tailoring is set up wrong. {_ASK} to fix it.",
                        fix=f"{unknown} — set one of {', '.join(sorted(be.PROVIDER_DEFAULTS))} "
                            "in the board's environment, or remove it.")]
        return [Gap(TAILOR_PROVIDER, YOU,
                    f"{unknown}. Use ⚙ Setup → Local evaluation to pick one, or clear it.")]
    if provider in agent_cli.HEADLESS_PROVIDERS:
        return _cli_gaps(provider, TAILOR_PROVIDER, "TAILOR_PROVIDER", hosted=hosted)
    if be._check_provider(provider):
        key = be._PROVIDER_KEYS[provider]
        if hosted:
            return [Gap(TAILOR_PROVIDER, YOU,
                        f"Résumé tailoring is set to use {provider}, and this board has no "
                        f"{provider} key. Add it in ⚙ Setup, or choose another tailoring "
                        "provider there.")]
        return [Gap(TAILOR_PROVIDER, YOU,
                    f"TAILOR_PROVIDER is {provider} but {key} isn't set. Use ⚙ Setup → Local "
                    "evaluation to add it, or add it to .env.")]
    module = be.provider_sdk_missing(provider)
    if module:
        if hosted:
            return [Gap(TAILOR_PROVIDER, ADMIN,
                        "This server is missing the software for its résumé-tailoring "
                        f"provider ({module}). {_ASK}.",
                        fix=f"The Python package {module} ({provider}'s SDK, for "
                            f"TAILOR_PROVIDER) isn't installed — {_BOARD_PACKAGE}, as "
                            "requirements-board.txt does.")]
        return [Gap(TAILOR_PROVIDER, YOU,
                    f"TAILOR_PROVIDER is {provider}, which needs the Python package {module}, "
                    "which isn't installed here. Run ./setup.sh again to install it.")]
    return []


def resume_pdf_gap(*, hosted: bool) -> Gap | None:
    """Whether this server can make a résumé PDF: LibreOffice for the render,
    python-docx and pdfplumber for the one-page fit (pipeline/soffice.py, which
    asks without importing either). Never blocks: without them a kit still has
    the posting, a cover letter, the answers and the person's own résumé."""
    no_soffice = soffice.find_soffice() is None
    packages = soffice.pdf_tools_missing()
    if not no_soffice and not packages:
        return None
    if hosted:
        fixes = []
        if no_soffice:
            fixes.append("soffice isn't on the board's PATH (or SOFFICE_PATH) — "
                         f"{_BOARD_PACKAGE}")
        if packages:
            fixes.append(f"the Python packages {' and '.join(packages)} aren't installed — "
                         f"{_BOARD_PACKAGE}, as requirements-board.txt does")
        return Gap(RESUME_PDF, ADMIN,
                   "This server can't make résumé PDFs yet, so kits come without a tailored "
                   f"résumé. {_ASK}.", blocks=False, fix="; ".join(fixes) + ".")
    if no_soffice:
        return Gap(RESUME_PDF, YOU, "LibreOffice isn't installed, so kits come without a "
                                    "tailored résumé — install it (https://www.libreoffice.org) "
                                    "to have one made.", blocks=False)
    return Gap(RESUME_PDF, YOU, f"{' and '.join(packages)} aren't installed, so kits come "
                                "without a tailored résumé — run ./setup.sh again to install "
                                "them.", blocks=False)


def kit_gaps(career_ops: Path, *, hosted: bool) -> list[Gap]:
    """Build an apply kit for one role (pipeline/apply_kit.py), in the order
    the route's pre-flight refuses: the providers its letter and its résumé
    call, the profile, then whether a tailored résumé can be made — which
    never blocks. A blocking gap stops only a build that would spend
    (apply_kit.would_spend): a kit is still read, and a build with nothing to
    call the AI for still runs."""
    gaps = provider_gaps(hosted=hosted) + tailor_provider_gaps(hosted=hosted)
    gaps += [g for g in (profile_gap(career_ops, hosted=hosted),
                         resume_pdf_gap(hosted=hosted)) if g]
    return gaps


def interview_prep_gaps(career_ops: Path, *, hosted: bool) -> list[Gap]:
    """Write interview prep for one role (pipeline/app/skills.py,
    interview_prep_markdown): the provider its one call goes to and the profile
    it reads. Nothing it writes reaches the tracker, so no merge gap; and it
    reads no link, so no `requests` limit."""
    gap = profile_gap(career_ops, hosted=hosted)
    return provider_gaps(hosted=hosted) + ([gap] if gap else [])


def application_gaps(career_ops: Path, *, hosted: bool, root: Path, ask: bool = False) -> list[Gap]:
    """Fill in an application form and send it (pipeline/apply_form.py): somewhere to run
    its browser, the profile, and the person's never-apply list. A hosted board's own
    process holds its keys and reaches the home network, and a browser full of strangers'
    pages may do neither, so there it takes a form filler that runs as a service
    (FORM_RUNNER_SOCKET); without one it is a limit. `ask` has that service answer, which
    is more than a page load should cost. The kit it builds has gaps of its own
    (kit_gaps), which stop only a build that would spend."""
    gaps, at = [], os.environ.get(form_runner.SOCKET_ENV, "").strip()
    if hosted and not at:
        return [Gap(FORM_FILLER, ADMIN, "This board can't fill in application forms yet. " + _ASK + ".",
                    fix="Filling in forms on a hosted board needs the form filler as a service of its own "
                        "(README, \"A form filler for a hosted board\").", limit=NO_FORMS)]
    if at:
        if problem := _service_problem(at, ask=ask):
            gaps.append(Gap(FORM_FILLER, ADMIN if hosted else YOU,
                            "The form filler isn't running." + (f" {_ASK}." if hosted else f" {problem}"), fix=problem))
    elif not _importable("playwright"):
        gaps.append(Gap(FORM_FILLER, YOU, "Filling in forms needs Playwright, which isn't installed. In this copy's Python "
                                          "environment, run: pip install -r requirements-forms.txt"))
    if gap := profile_gap(career_ops, hosted=hosted):
        gaps.append(gap)
    from pipeline.applications import Refused
    try:
        from pipeline import apply_form
        apply_form.read_rules(root)
    except Refused as exc:
        gaps.append(Gap(NEVER_APPLY, ADMIN if hosted else YOU, str(exc), fix=_RULES_FIX if hosted else ""))
    except ImportError:                          # no yaml: nothing here could have been set up
        pass
    return gaps


_RULES_FIX = ("The board's config/search.yml has no `never_apply` list under `filter` (`never_apply: []` for nobody), or "
              "a setting in it can't be read. Put it right in the person's own copy and seed that file again "
              "(README, \"A form filler for a hosted board\").")


def _service_problem(at: str, *, ask: bool) -> str:
    """What is wrong with the form filler's service, for whoever runs it."""
    if not os.access(at, os.W_OK):
        return f"{form_runner.SOCKET_ENV} names {at}, which isn't there or isn't this user's to connect to."
    if ask:
        from pipeline.applications import Refused
        try:
            from pipeline import apply_form
            runner = apply_form.filler()
            try:
                apply_form.greet(runner)
            finally:
                runner.give_up()
                runner.end()
        except ImportError as exc:
            return f"The form filler can't be asked: {exc}."
        except Refused as exc:                   # its first sentence: the rest is for the person
            return f"{str(exc).split('.')[0]}. Look at the service behind {at}, and its log."
    return ""


def first_blocker(gaps: list[Gap]) -> Gap | None:
    """The gap a person is told about: the first that stops the feature."""
    return next((g for g in gaps if g.blocks), None)


def summarize(gaps: list[Gap], *, hosted: bool, for_admin: bool = False) -> dict:
    """The shape every reader shares (see the module docstring). `who` is the
    first blocker's; with none it is whoever would fix a gap on this board, so
    it is always one of the two. `for_admin` adds each gap's `fix`, and the
    first blocker's beside its `message`: the admin's reader, never the page."""
    blocker = first_blocker(gaps)

    def entry(g: Gap) -> dict:
        d = {"code": g.code, "who": g.who, "message": g.message, "blocks": g.blocks}
        return {**d, "fix": g.fix} if for_admin else d

    summary = {
        "available": blocker is None,
        "missing": [entry(g) for g in gaps if not g.limit],
        "limits": [g.limit for g in gaps if g.limit],
        "who": blocker.who if blocker else (ADMIN if hosted else YOU),
        "message": blocker.message if blocker else "",
    }
    if for_admin:
        summary["fix"] = blocker.fix if blocker else ""
    return summary


# The checkout this module is part of: where setup-profile.mjs and the root
# node_modules are when a caller names no other.
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def report(career_ops: Path, *, hosted: bool, root: Path | None = None,
           for_admin: bool = False) -> dict[str, dict]:
    """Every feature's readiness, keyed by feature. `hosted` is a remote
    owner's view of a hosted board: the admin's gaps say to ask, and the merge
    must be able to run; otherwise a local copy, as it has always behaved.
    `root` is the checkout (default: this one). `for_admin` is `hosted check`
    asking: each admin gap also carries what the admin does about it (`fix`)."""
    career_ops = Path(career_ops)
    root = Path(root) if root is not None else _REPO_ROOT
    add_job = summarize(add_job_gaps(career_ops, hosted=hosted), hosted=hosted,
                        for_admin=for_admin)
    return {
        # paste_only predates `limits` and stays for the page that reads it.
        "add_job": {**add_job, "paste_only": PASTE_ONLY in add_job["limits"]},
        "setup": summarize(setup_gaps(root, hosted=hosted), hosted=hosted, for_admin=for_admin),
        "run_daily": summarize(run_daily_gaps(hosted=hosted), hosted=hosted,
                               for_admin=for_admin),
        "recheck": summarize(recheck_gaps(hosted=hosted), hosted=hosted, for_admin=for_admin),
        "kit": kit_feature(career_ops, hosted=hosted, for_admin=for_admin),
        "interview_prep": summarize(interview_prep_gaps(career_ops, hosted=hosted),
                                    hosted=hosted, for_admin=for_admin),
        "application": summarize(application_gaps(career_ops, hosted=hosted, root=root, ask=for_admin),
                                 hosted=hosted, for_admin=for_admin),
    }


def kit_feature(career_ops: Path, *, hosted: bool, for_admin: bool = False) -> dict:
    """The apply kit's entry in `report`, which the kit's own view repeats:
    the shared shape, and `tailors` — whether a kit can come with a tailored
    résumé, so the page can say before a build that it will not."""
    kit = summarize(kit_gaps(Path(career_ops), hosted=hosted), hosted=hosted,
                    for_admin=for_admin)
    return {**kit, "tailors": not any(g["code"] == RESUME_PDF for g in kit["missing"])}
