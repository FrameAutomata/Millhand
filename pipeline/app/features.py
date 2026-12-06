"""What this board can do right now, and for each thing it cannot, what is
missing and who can fix it.

One answer with three readers: /api/capabilities (the page disables a control
and shows the sentence), Add-Job's pre-flight (the route refuses with the same
sentence before anything is spent) and `python -m pipeline.hosted check` (the
admin's view of a board). Asked separately, the page could offer what the route
then refuses, which is the failure this module exists to rule out.

A feature is a list of gaps, each one a small named check that returns what is
missing (`Gap`); `report` folds each list into the shape the readers share. A
later feature (a résumé PDF, a cover letter, a re-check) is another list of
checks, most of them already here.

Cheap and side-effect free, because the page asks on every load: no network, no
subprocess, no gh, nothing written. FastAPI-free, and nothing here pulls yaml or
a provider SDK at import (pipeline.handoff does both), because `hosted check`
must be able to name a missing dependency without needing one to start.
"""
from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path
from typing import NamedTuple

from pipeline import batch_evaluate as be
from pipeline._batch_common import read_text

# The codes `missing` carries. The page and `hosted check` read them; the route
# maps them to an HTTP status.
PROVIDER_KEY = "provider_key"
PROVIDER_SDK = "provider_sdk"
CANDIDATE_PROFILE = "candidate_profile"
REQUESTS = "requests"
NODE = "node"
CAREER_OPS_CHECKOUT = "career_ops_checkout"
CAREER_OPS_DEPS = "career_ops_deps"

YOU = "you"
ADMIN = "admin"

# Hosted, every gap in this list is the admin's: the person has no terminal,
# and the Setup wizard does not run on the hosted page yet, so even their own
# profile is something only the admin can put on the server. Every hosted
# sentence ends by saying so, because a disabled button with no remedy leaves
# the person nothing to do.
_ASK = "Ask whoever runs this server"
# Also what a hosted Add-Job is refused with when it brings no description to
# read instead (server._add_job_preflight), so the two say the same thing.
NO_LINKS = "This server can't open links yet — paste the job description instead."


class Gap(NamedTuple):
    """One thing a feature is missing. `blocks` is False for a gap the feature
    works around (paste-only without `requests`) or that a local copy has always
    tolerated (the merge runs later)."""
    code: str
    who: str
    message: str
    blocks: bool = True


# ── the checks ───────────────────────────────────────────────────────────────

def provider_gaps(*, hosted: bool) -> list[Gap]:
    """The evaluation provider: one is chosen, its key is set, its SDK imports.
    Read through batch_evaluate's own detection, which is what the evaluation
    then calls, so the answer here cannot name a different provider. Looked up
    on the module at call time, so a test can stand one in."""
    provider = be._detect_provider()
    if not provider or provider not in be.PROVIDER_DEFAULTS:
        if hosted:
            return [Gap(PROVIDER_KEY, ADMIN,
                        f"This server has no AI provider set up yet. {_ASK} to add one.")]
        if provider:
            msg = (f"BATCH_PROVIDER is {provider!r}, which isn't a provider this knows. "
                   "Use ⚙ Setup → Local evaluation to pick one.")
        else:
            msg = ("No LLM provider configured. Use ⚙ Setup → Local evaluation to pick "
                   "one, or add an API key to .env.")
        return [Gap(PROVIDER_KEY, YOU, msg)]
    if be._check_provider(provider):
        if hosted:
            return [Gap(PROVIDER_KEY, ADMIN,
                        f"This server has no key for its AI provider yet. {_ASK} to add one.")]
        return [Gap(PROVIDER_KEY, YOU,
                    f"{provider} is the chosen provider but {be._PROVIDER_KEYS[provider]} "
                    "isn't set. Use ⚙ Setup → Local evaluation to add it, or add it to .env.")]
    module = be.provider_sdk_missing(provider)
    if module:
        if hosted:
            return [Gap(PROVIDER_SDK, ADMIN,
                        "This server is missing the software for its AI provider "
                        f"({module}). {_ASK}.")]
        return [Gap(PROVIDER_SDK, YOU,
                    f"{provider} needs the Python package {module}, which isn't installed "
                    "here. Run ./setup.sh again to install it.")]
    return []


def profile_gap(career_ops: Path, *, hosted: bool) -> Gap | None:
    """Whether the candidate's CV or profile is on disk — the check the
    evaluation prompt's builder makes (`server._load_eval_system_prompt`), and
    it asks here so the two cannot drift. A file that cannot be read counts as
    absent: the evaluation could not read it either."""
    for rel in ("cv.md", "config/profile.yml"):
        try:
            if read_text(career_ops / rel):
                return None
        except (OSError, UnicodeDecodeError):
            continue
    if hosted:
        return Gap(CANDIDATE_PROFILE, ADMIN,
                   f"Your profile isn't on this server yet. {_ASK} to set it up.")
    return Gap(CANDIDATE_PROFILE, YOU,
               "cv.md and profile.yml not found in career-ops. Complete the Setup wizard first.")


def link_gap(*, hosted: bool) -> Gap | None:
    """Whether the server can open a link at all. Without `requests` a pasted
    description still evaluates, so this makes a feature paste-only rather than
    unavailable."""
    if _importable("requests"):
        return None
    if hosted:
        return Gap(REQUESTS, ADMIN, NO_LINKS, blocks=False)
    return Gap(REQUESTS, YOU, "The Python package requests isn't installed, so links can't "
                              "be opened — paste the job description instead.", blocks=False)


# What each merge prerequisite is, in the words a hosted refusal uses.
_MERGE_NEEDS = {
    NODE: "Node.js isn't installed",
    CAREER_OPS_CHECKOUT: "career-ops isn't installed",
    CAREER_OPS_DEPS: "career-ops' packages aren't installed",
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
                                         f"({_MERGE_NEEDS[code]}). {_ASK}."))
        else:
            gaps.append(Gap(code, YOU, "An evaluated job waits in career-ops/batch/"
                                       "tracker-additions until it can be merged "
                                       f"({_MERGE_NEEDS[code]}).", blocks=False))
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


def first_blocker(gaps: list[Gap]) -> Gap | None:
    """The gap a person is told about: the first that stops the feature."""
    return next((g for g in gaps if g.blocks), None)


def summarize(gaps: list[Gap], *, hosted: bool) -> dict:
    """The shape every reader shares. `who` is the first blocker's; with none it
    is whoever would fix a gap on this board, so it is always one of the two."""
    blocker = first_blocker(gaps)
    return {
        "available": blocker is None,
        "missing": [g.code for g in gaps],
        "who": blocker.who if blocker else (ADMIN if hosted else YOU),
        "message": blocker.message if blocker else "",
    }


def report(career_ops: Path, *, hosted: bool) -> dict[str, dict]:
    """Every feature's readiness, keyed by feature. `hosted` is a remote
    owner's view of a hosted board: gaps are the admin's and the merge must be
    able to run; otherwise a local copy, as it has always behaved."""
    career_ops = Path(career_ops)
    add_job = add_job_gaps(career_ops, hosted=hosted)
    return {
        "add_job": {**summarize(add_job, hosted=hosted),
                    "paste_only": any(g.code == REQUESTS for g in add_job)},
    }
