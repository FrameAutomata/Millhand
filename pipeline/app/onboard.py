"""Onboarding orchestration for the UI.

Turns a web-form payload + an uploaded resume into the four artifacts the cloud
pipeline needs (search.yml, profile.yml, cv.md, _profile.md) and the base64
blobs that become GitHub secrets. Generation itself is delegated to
`setup-profile.mjs --from-json` so there's a single source of truth for how a
profile is built; this module only maps the form, runs node, and reads back the
results. Kept off server.py so the HTTP layer stays declarative.
"""

import base64
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

from pipeline._batch_common import atomic_write_text, node_env
from pipeline.batch_evaluate import _PROVIDER_KEYS
from pipeline.career_ops_map import enabled as map_enabled
from pipeline.daily_digest import SECRET_VARS as _DIGEST_SECRET_VARS
# Borrowed from handoff, which reads the same career-ops/config/profile.yml for
# the browser agent's standing answers: how to tolerate a half-written file
# (_load_yaml_or_empty), how to read a sub-section (_dsect), and what a yes/no in
# THIS file means (_as_bool — a quoted "false" is a truthy string). Private names,
# but two readers of one file must not carry two policies for it.
from pipeline.handoff import _as_bool, _dsect, _load_yaml_or_empty, target_roles
from pipeline.sites import SUPPORTED_SITES, keep_supported, normalize_pass, resolve_sites
from pipeline.tailoring_guidance import guidance_path, read_guidance

# US states (50 + DC) and Canadian provinces — mirror of the sets in
# setup-profile.mjs, used to keep "City, ST" pairs together and infer country.
_US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC",
}
_CA_PROVINCES = {
    "AB", "BC", "MB", "NB", "NL", "NS", "ON", "PE", "QC", "SK", "NT", "NU", "YT",
}

# What makes a Locations-field chunk a remote pass. One constant because both
# directions of the round-trip test it — build_onboarding_json writing the pass,
# and _location_chunk reading it back — and widening one copy alone would show a
# location the wizard then writes back as non-remote.
_REMOTE_RE = re.compile(r"\bremote\b", re.I)

# provider name (as the UI sends it) -> the secret the workflows read. Derived
# from the eval stage's own key table so a provider added there automatically
# reaches the wizard (this used to be a hand-copy that had to be edited in
# lockstep — the DeepSeek addition proved the drift risk).
PROVIDER_SECRETS = dict(_PROVIDER_KEYS)

# The daily digest's delivery secrets (Discord webhook, SMTP), by the same rule:
# the names are the digest module's own, so the wizard's status check and the
# workflow's env cannot drift from what the sender reads.
DIGEST_SECRET_NAMES = tuple(_DIGEST_SECRET_VARS)
# Wizard form field → digest secret, derived from the names (DIGEST_SMTP_PASS
# ↔ digest_smtp_pass) so the table and the sender cannot name different
# things. onboard_submit iterates it: every non-blank field is written under
# its secret; blank keeps the existing one. /api/onboard/status answers "is a
# channel configured" from the two constants after it.
DIGEST_FORM_SECRETS = {name.lower(): name for name in DIGEST_SECRET_NAMES}
DIGEST_DISCORD_SECRET = "DIGEST_DISCORD_WEBHOOK"
DIGEST_EMAIL_REQUIRED = ("DIGEST_EMAIL_TO", "DIGEST_SMTP_HOST")
for _n in (DIGEST_DISCORD_SECRET, *DIGEST_EMAIL_REQUIRED):
    assert _n in DIGEST_SECRET_NAMES, _n

# Digest fields that are CONFIGURATION and may sit in the plain-text sidecar:
# an address, a host, a port and a username, kept so a revisit prefills them.
# Everything else the wizard forwards to gh.set_secret is a CREDENTIAL by
# default and must be stripped. Deny-by-default because the risk is the secret
# the digest grows NEXT: the guard used to ask whether a secret's NAME read as
# a credential (WEBHOOK|PASS|TOKEN|KEY|SECRET), and a plausible new one —
# DIGEST_SLACK_URL, DIGEST_TEAMS_HOOK, DIGEST_TELEGRAM_CHAT_ID — matches none
# of those words, so it would have been written verbatim into
# .ui-cache/onboarding.json with the test still green. Naming a field as
# configuration is now a deliberate line here.
SIDECAR_KEEPABLE_DIGEST_FIELDS = frozenset({
    "digest_email_to", "digest_smtp_host", "digest_smtp_port",
    "digest_smtp_user", "digest_email_from",
})

# Form fields that are CREDENTIALS and must never reach the sidecar on disk:
# the provider key, the Discord webhook URL (whoever holds it can post to the
# channel) and the SMTP password. A table rather than a `!= "api_key"` so the
# next secret the wizard learns to write is one line here —
# tests/test_app_onboard.py checks every digest field that is not on the
# keep-list above is listed.
SECRET_FORM_FIELDS = frozenset({"api_key", "digest_discord_webhook", "digest_smtp_pass"})

# Form fields the wizard no longer has (#227): the four self-identification
# answers and the three site-consent toggles that sat beside them. Dropped from
# the sidecar with the secrets, because a browser tab opened before the upgrade
# still submits them, and the sidecar is the one place they would survive the
# Save that removes them from profile.yml — and dropped again when it is READ
# (load_sidecar), since one written before the upgrade still holds them, which
# is also when such a sidecar is rewritten without them.
RETIRED_FORM_FIELDS = frozenset({
    "eeo_gender", "eeo_race", "eeo_veteran", "eeo_disability",
    "data_processing_consent", "save_answers", "share_answers",
})
_SIDECAR_DROPPED_FIELDS = SECRET_FORM_FIELDS | RETIRED_FORM_FIELDS

# Generated file -> secret name. The first four are required by the workflow;
# PROFILE_MD_B64 is optional but always generated, so we include it.
# ARTICLE_DIGEST_B64 is optional AND only produced when the (best-effort,
# LLM-grounded) article-digest generation succeeded — collect_secret_blobs
# includes it only when the file exists.
SECRET_FILES = {
    "SEARCH_CONFIG_B64": "config/search.yml",
    "RESUME_TXT_B64": "resumes/resume.txt",
    "CV_MD_B64": "career-ops/cv.md",
    "PROFILE_YML_B64": "career-ops/config/profile.yml",
    "PROFILE_MD_B64": "career-ops/modes/_profile.md",
    "ARTICLE_DIGEST_B64": "career-ops/article-digest.md",
}
REQUIRED_SECRETS = ["SEARCH_CONFIG_B64", "RESUME_TXT_B64", "CV_MD_B64", "PROFILE_YML_B64"]
# What each required secret holds, in the words a person reads: what a Save
# would replace in their copy's cloud setup (cloud_setup_at_risk), and what it
# saved on this machine before GitHub refused the rest.
SETUP_WORDS = {
    "SEARCH_CONFIG_B64": "your job search settings",
    "RESUME_TXT_B64": "your résumé",
    "CV_MD_B64": "your CV",
    "PROFILE_YML_B64": "your profile",
}
assert list(SETUP_WORDS) == REQUIRED_SECRETS
# The example setup.sh copies to config/search.yml before anyone answers a
# question: a search.yml still byte-identical to it says nothing about this
# person (the reason is_configured does not count it either).
SEARCH_EXAMPLE = "config/search.example.yml"

# GitHub caps a repository secret at 48 KB. PROFILE.md is the one append-only,
# agent-grown secret source, so we bound the base64 blob and skip it (the cloud
# degrades to the seed profile) rather than fail the whole onboard when it
# outgrows the cap — which would also strand the provider-key write that follows.
# The Save then removes the copy sent before it (profile_master_too_big), which
# would otherwise outrank those seeds.
PROFILE_MASTER_MAX_B64 = 45_000

# Sidecar of the last submitted onboarding payload (minus the API key), so a
# second visit to the wizard prefills every field instead of forcing the user
# to re-fill the whole form just to tweak one knob like `results_wanted`.
# Lives under .ui-cache/ — already gitignored. Excludes the API key so the
# file is safe to keep on disk; provider key stays in GitHub Secrets.
#
# It answers "did someone submit THIS WIZARD before", which is not the same
# question as "is this copy configured" — and only the second one may gate
# prefill or the resume requirement. Gating on the sidecar made every copy set
# up another way (`node setup-profile.mjs`, or writing the files by hand) look
# first-time forever: no prefill, and a resume upload nothing could satisfy,
# which walled off every later step including the only UI path to writing a
# local provider key (#145). See derive_form / is_configured below.
_SIDECAR_NAME = Path(".ui-cache") / "onboarding.json"


# The generator script lives at the repo root regardless of which working dir
# we run it in (production: the repo; tests: an isolated tmp dir).
_SCRIPT = Path(__file__).resolve().parent.parent.parent / "setup-profile.mjs"


def save_sidecar(root: Path, payload: dict) -> None:
    """Persist the last-submitted onboarding form (minus every field in
    SECRET_FORM_FIELDS and RETIRED_FORM_FIELDS) so the wizard can prefill on its
    next visit. Never raises — sidecar persistence is a UX nicety; failures
    shouldn't fail the onboarding submission."""
    sidecar = root / _SIDECAR_NAME
    try:
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        snapshot = {k: v for k, v in payload.items() if k not in _SIDECAR_DROPPED_FIELDS}
        sidecar.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    except OSError:
        pass


def load_sidecar(root: Path) -> dict | None:
    """Return the saved onboarding payload, or None if there isn't one yet
    or the file is unreadable. The wizard uses it for prefill.

    RETIRED_FORM_FIELDS are dropped from it, and a sidecar saved before #227
    that still holds any is rewritten without them (`_drop_retired_fields`),
    since otherwise the answers stay on disk until the next Save."""
    sidecar = root / _SIDECAR_NAME
    if not sidecar.exists():
        return None
    try:
        raw = sidecar.read_bytes()
        saved = json.loads(raw.decode("utf-8"))
    except (ValueError, OSError):       # bad JSON, bad UTF-8, unreadable
        return None
    if not isinstance(saved, dict):
        return None
    kept = {k: v for k, v in saved.items() if k not in RETIRED_FORM_FIELDS}
    if len(kept) != len(saved):
        _drop_retired_fields(sidecar, raw, kept)
    return kept


def _drop_retired_fields(sidecar: Path, raw: bytes, kept: dict) -> None:
    """Rewrite `sidecar`, read as `raw`, as `kept` (#227): atomically, in
    save_sidecar's format and with the file's own permission bits, and only if
    nothing has written it since it was read — a Save landing in between wrote
    no retired field, and the older text must not replace it. Resolved first,
    as `scrub_profile_yml_file` is: replacing a symlinked sidecar's link left
    the answers in the file it pointed at. Never raises: a sidecar left as it
    was is the next read's to retry."""
    try:
        target = sidecar.resolve()
        mode = stat.S_IMODE(target.stat().st_mode)
        if target.read_bytes() != raw:
            return
        atomic_write_text(target, json.dumps(kept, indent=2), mode=mode)
    except Exception:
        pass


# ── what this copy is actually configured with ─────────────────────────────
#
# Prefill reads the files a RUN uses — career-ops/config/profile.yml and
# config/search.yml — with the sidecar supplying only what has no home in them.
# Two consequences of that split, both deliberate:
#
#   * The files WIN on every field both carry. They are what the pipeline acts
#     on, so they are what the wizard must show before it offers to overwrite
#     them, and a hand edit made since the last submit is the newer answer.
#   * A field missing or BLANK in the files is not an answer — it is a field the
#     setup route never filled — so it is omitted here and the sidecar keeps it.
#     Emitting "" would win the merge and then render as an empty box, which is
#     the symptom this exists to fix.
#
# The rest of the Narrative step (deal-breakers, flexibility, portfolio) is the
# sidecar's remaining job: setup-profile.mjs renders it into
# career-ops/modes/_profile.md as prose, under headings the file's own banner
# invites the user to rewrite, so there is nothing there to read back reliably.
# Its headline and exit story reach profile.yml since #161 and read back like
# every other field (`_PROFILE_TEXT_FIELDS["narrative"]`).
#
# config/search.yml deliberately, not search.local.yml: the wizard writes and
# ships the shared/cloud config (setup-profile.mjs writes that path, and
# SEARCH_CONFIG_B64 is made from it), and the local override has its own editor.


def _text(value) -> str:
    """A scalar as a trimmed string. Lists join as the CSV the form fields use —
    through _split_csv, which is the same rule read the other way, so the two
    halves of a round-trip can't disagree about dropping blanks."""
    if isinstance(value, (list, tuple)):
        return ", ".join(_split_csv(value))
    if value is None or isinstance(value, (dict, bool)):
        return ""
    return str(value).strip()


def _put(out: dict, key: str, value) -> None:
    """Record a derived field, dropping the blanks. See the note above on why an
    empty file value must not win the merge."""
    text = _text(value)
    if text:
        out[key] = text


# form field -> profile.yml key, per section. A table rather than 20 near-identical
# _put lines so this can be read in one screen against build_onboarding_json above,
# which is the same mapping in the other direction. Only the pairs whose value is
# free text live here; target_roles and the booleans need their own handling below,
# and the tailoring guidance is not in profile.yml at all any more (derive_form).
_PROFILE_TEXT_FIELDS = {
    "candidate": {"name": "full_name", "email": "email", "phone": "phone",
                  "location": "location", "linkedin": "linkedin",
                  "github": "github", "website": "portfolio_url"},
    "location": {"street": "street", "state": "state", "postal_code": "postal_code"},
    "compensation": {"comp_target": "target_range", "comp_min": "minimum",
                     "location_flexibility": "location_flexibility"},
    "work_authorization": {"citizenship": "citizenship",
                           "work_permit_type": "work_permit_type",
                           "work_auth_regions": "legally_authorized_to_work_in",
                           "eligible_countries": "eligible_countries"},
    # The Narrative step's two prose answers now reach profile.yml (#161), so
    # they read back like every other field; the rest of that step (deal-
    # breakers, flexibility, portfolio) is rendered only into _profile.md and
    # still lives in the sidecar alone.
    "narrative": {"headline": "headline", "exit_story": "exit_story"},
}

# form field -> (section, profile.yml key) for the yes/no answers.
_PROFILE_BOOL_FIELDS = {
    "requires_sponsorship": ("work_authorization", "requires_sponsorship"),
}


def derive_from_profile(profile: dict) -> dict:
    """Wizard fields read back out of career-ops/config/profile.yml."""
    out: dict = {}
    for section, fields in _PROFILE_TEXT_FIELDS.items():
        src = _dsect(profile, section)
        # `narrative.derived` names the fields the generator filled from the
        # résumé rather than the wizard. Those are not answers (the rule the
        # header above states), so they read back blank: the step's "left
        # blank, derived" copy holds in edit mode, and a new résumé re-derives
        # them on the next Save instead of the old sentence surviving it.
        derived = src.get("derived")
        derived = set(derived) if isinstance(derived, list) else set()
        for form_key, yaml_key in fields.items():
            if yaml_key in derived:
                continue
            _put(out, form_key, src.get(yaml_key))

    # Every role the user named (handoff.target_roles); the evaluator and the
    # PROFILE.md seed read the same list (#209).
    _put(out, "target_roles", [r["name"] for r in target_roles(profile)])

    # Booleans, where BOTH values are answers — so they're keyed on the key being
    # present rather than on the value being non-blank, and serialized the way the
    # form does (a "yes"/"no" select). Read through handoff's _as_bool, which
    # already owns what a yes/no in THIS file means: a quoted
    # `requires_sponsorship: "false"` is a truthy Python string, so plain
    # truthiness would prefill "yes" and the next Save would write that inversion
    # back. A value it can't read at all is left to the sidecar rather than guessed.
    for field, (section, key) in _PROFILE_BOOL_FIELDS.items():
        src = _dsect(profile, section)
        if key in src:
            answer = _as_bool(src[key])
            if answer is not None:
                out[field] = "yes" if answer else "no"
    return out


def search_entries(cfg: dict) -> list:
    """The raw per-search mappings in a search config — a `searches:` list, or the
    legacy single `search:` mapping, exactly as pipeline.scrape.load_searches reads
    them. Entries are returned verbatim, including malformed ones; each caller
    applies its own policy (the wizard's prefill skips non-mappings, the UI's save
    endpoint refuses the config outright).

    Here rather than in server.py because `pipeline.scrape` is unimportable from
    the UI venv (jobspy), so ONE app-side mirror of the shape rule is unavoidable
    — two was not. Retiring the legacy `search:` key in one copy and not the other
    would have the save endpoint 400 a config the wizard happily prefills from."""
    if not isinstance(cfg, dict):
        return []
    if "searches" in cfg:
        entries = cfg["searches"]
        return entries if isinstance(entries, list) else []
    single = cfg.get("search")
    return [single] if single is not None else []


def _search_passes(cfg: dict) -> list[dict]:
    """The search passes in `cfg`, normalized so an option counts as set here
    exactly when JobSpy would act on it (`easy_apply: "true"` is a live filter;
    `is_remote: "false"` is not)."""
    return [normalize_pass(e) for e in search_entries(cfg) if isinstance(e, dict)]


def _location_chunk(p: dict) -> str:
    """One pass as the Locations-field chunk that produced it.

    Prefer the pass NAME: setup-profile.mjs writes `name: loc.raw`, the text the
    user typed, so when it still round-trips it is the answer rather than a
    restatement of it — the wizard promises the fields show what's in effect, and
    rewriting someone's "US Remote" to "Remote United States" breaks that promise
    on a config the wizard itself wrote.

    Otherwise rebuild from what the pass searches. A remote pass is spelled
    "Remote <where>" rather than the parenthetical "Remote (<where>)": both
    round-trip a wizard-written config, whose remote passes always carry a
    comma-free country (infer_remote_location), but only the prefix survives a
    hand-written `location: "Dallas, TX"` — parse_locations rejoins "City, ST"
    pairs and "TX)" is not a state code.
    """
    where = _text(p.get("location"))
    name = _text(p.get("name"))
    if name and _rebuild_location(name) == (where, bool(p.get("is_remote"))):
        return name
    if not where:
        return ""
    return where if _REMOTE_RE.search(where) else (
        f"Remote {where}" if p.get("is_remote") else where)


def _rebuild_location(chunk: str) -> tuple[str, bool]:
    """The (location, is_remote) a Locations-field chunk scrapes as — the same
    derivation build_onboarding_json runs, so `_location_chunk` can ask whether a
    pass name still describes the pass rather than assuming it does."""
    if len(parse_locations(chunk)) != 1:
        return ("", False)      # splits into several chunks; not one pass's name
    is_remote = bool(_REMOTE_RE.search(chunk))
    country = infer_country(chunk)
    return (infer_remote_location(country) if is_remote else chunk, is_remote)


def derive_from_search(cfg: dict) -> dict:
    """Wizard fields read back out of config/search.yml."""
    passes = _search_passes(cfg)
    out: dict = {}
    avoid = _dsect(cfg, "filter").get("negative_titles")
    _put(out, "negative_roles", avoid)
    if avoid == []:                 # what setup writes for "nothing to avoid", so an answer
        out["negative_roles"] = ""
    if not passes:
        return out

    chunks: list[str] = []
    for p in passes:
        if p.get("easy_apply"):
            continue        # not a location of its own — it re-uses one below
        chunk = _location_chunk(p)
        if chunk and chunk not in chunks:
            chunks.append(chunk)
    _put(out, "locations", chunks)

    for key in ("results_wanted", "hours_old", "distance"):
        _put(out, key, next((p[key] for p in passes if p.get(key)), None))

    sites = {s.lower() for p in passes for s in resolve_sites(p)[0]}
    if sites:
        out["sites"] = [s for s in SUPPORTED_SITES if s in sites]
    # Both values are answers, and there is a pass list to judge it against.
    out["include_easy_apply"] = any(p.get("easy_apply") for p in passes)
    out["career_ops_map"] = map_enabled(cfg)
    return out


# Every per-pass key setup-profile.mjs's buildPass writes. A Save rewrites
# `searches:` wholesale from the wizard's own fields, so anything a pass carries
# that is NOT in here is dropped outright.
_PASS_KEYS_WRITTEN = {
    "name", "search_terms", "sites", "results_wanted", "location",
    "country_indeed", "linkedin_fetch_description",
    "easy_apply", "is_remote", "hours_old", "distance",
}


def search_detail_at_risk(path: Path) -> list[str]:
    """What a Save would silently take away from THIS search config.

    Saving has always rewritten `searches:` wholesale from six form fields — and
    that cost nothing while only wizard-written configs ever reached the wizard,
    because rewriting one reproduces it. Inviting hand-written and CLI-written
    configs in (#145) makes the flattening reachable and invisible: someone who
    opens Setup to change `results_wanted` can lose a `job_type` filter, a
    `linkedin_company_ids` list, or a country the wizard re-infers differently.
    So say it, on the Search and Review steps, rather than let Save be the way
    they find out.

    Deliberately precise rather than exhaustive. `search_terms` is rewritten too,
    from Target roles via the generator's own expansion — but predicting whether
    that reproduces the current list means mirroring `expandSearchTerms` from
    setup-profile.mjs in Python, and a warning that fires on every config
    (including every wizard-written one) is wallpaper, not information.
    """
    cfg = _load_yaml_or_empty(path)
    dropped: set[str] = set()
    notes: list[str] = []
    for p in search_entries(cfg):
        if not isinstance(p, dict):
            continue
        dropped |= set(p) - _PASS_KEYS_WRITTEN
        p = normalize_pass(p)
        where = _text(p.get("location"))
        if not where:
            continue
        chunk = _location_chunk(p)
        # The Locations field can't hold every location: parse_locations rejoins
        # only "City, ST" pairs, so "Berlin, Germany" comes back as two passes
        # rather than one, each with its country re-inferred.
        rebuilt, remote = _rebuild_location(chunk)
        if (rebuilt, remote) != (where, bool(p.get("is_remote"))):
            notes.append(f'the location "{where}" (the Locations field would '
                         f'split or re-target it)')
        elif _text(p.get("country_indeed")) not in ("", infer_country(chunk)):
            notes.append(f'country_indeed "{_text(p.get("country_indeed"))}" for '
                         f'"{where}" (it is re-inferred from the location text)')
    return sorted(dropped) + sorted(set(notes))


def derive_form(root: Path, career_ops: Path) -> dict:
    """The wizard form as the files this copy actually runs on describe it.

    Reads through handoff's `_load_yaml_or_empty`, which already tolerates a
    missing / unreadable / malformed profile.yml for the same reason and on the
    same file — one tolerance policy, not two. Prefill is a nicety: a half-written
    config must degrade to "nothing to prefill", never a 500 that costs the user
    the wizard entirely. The wizard says so out loud when that happens, rather
    than showing blank fields under a banner claiming they are current.

    The tailoring guidance is read the way every tailor reads it
    (`tailoring_guidance`: career-ops/config/tailoring.md, else an older copy's
    profile.yml key), so the box shows exactly what the tailors follow — and a
    Save on an older copy is what moves the key into the file. It is the one
    field whose blank is an answer: what the tailors follow, blank included,
    outranks the sidecar's older text, which would otherwise fill the box and be
    written back by the next Save — once there is a setup to follow (a guidance
    file or a profile.yml), since a bare checkout prefills nothing. A file that
    cannot be read is left to the sidecar instead, and `build_onboarding_json`
    is told to leave it alone."""
    profile_yml = career_ops / "config" / "profile.yml"
    derived = derive_from_profile(_load_yaml_or_empty(profile_yml))
    guidance = read_guidance(career_ops)
    if guidance is not None and (guidance or guidance_path(career_ops).is_file()
                                 or profile_yml.is_file()):
        derived["tailoring_instructions"] = guidance
    derived.update(derive_from_search(_load_yaml_or_empty(root / "config" / "search.yml")))
    return derived


def prefill_form(root: Path, career_ops: Path) -> dict:
    """Everything the wizard should render, sidecar under real files."""
    return {**(load_sidecar(root) or {}), **derive_form(root, career_ops)}


def is_configured(root: Path, career_ops: Path) -> bool:
    """Has this copy been set up — by ANY route?

    The question edit mode is really asking. Any of the artifacts a completed
    setup produces answers it, whichever tool produced them.

    config/search.yml is deliberately NOT evidence: setup.sh copies the example
    to it before the user has answered anything, so its existence says only that
    setup ran. It is still read for prefill — a file that exists but says
    nothing about this user is a fine prefill source and a bad gate."""
    return any(
        p.exists() for p in (
            career_ops / "config" / "profile.yml",
            career_ops / "cv.md",
            root / _SIDECAR_NAME,
        )
    )


def resume_on_file(root: Path) -> bool:
    """Is there a resume the wizard can submit without a fresh upload?

    Asked in the order onboard_submit falls back through, so the step-0 gate and
    the submit that follows it can't disagree: the resume.txt a previous submit
    extracted, else an explicit RESUME_PATH or a probed
    resumes/resume.{md,pdf,docx,odt} (which submit extracts for itself)."""
    from pipeline.resume_text import resolve_resume_path

    return (
        (root / "resumes" / "resume.txt").exists()
        or resolve_resume_path(os.environ.get("RESUME_PATH", ""), root).exists()
    )


def _setup_source_on_file(root: Path, secret: str, *, uploading_resume: bool) -> bool:
    """Whether this machine has what a Save turns into `secret`, so a Save
    replaces the cloud's copy with the person's own rather than with one made
    from nothing. The résumé's text is extracted BY the Save, from an upload or
    a résumé on disk; a search.yml still equal to the example is no answer."""
    if secret == "RESUME_TXT_B64":
        return uploading_resume or resume_on_file(root)
    source = root / SECRET_FILES[secret]
    if not source.is_file():
        return False
    if secret == "SEARCH_CONFIG_B64":
        example = root / SEARCH_EXAMPLE
        try:
            return not (example.is_file() and example.read_bytes() == source.read_bytes())
        except OSError:
            return True
    return True


def cloud_setup_at_risk(root: Path, present, *, uploading_resume: bool = False) -> list[dict]:
    """The required secrets the copy's repo already has (`present`, the
    secret NAMES gh lists) whose source this machine lacks, each as
    {"secret", "what"}. A Save there would replace the cloud's setup — a CV,
    a profile, a search the daily has been running on — with what the wizard
    generates from this form alone: a hosted board attached to a copy set up
    on a laptop has none of its files, and neither has a fresh clone. Empty
    when nothing would be lost, which is every first Save (no secrets yet)
    and every Save where the files are here."""
    present = set(present)
    return [{"secret": s, "what": SETUP_WORDS[s]} for s in REQUIRED_SECRETS
            if s in present
            and not _setup_source_on_file(root, s, uploading_resume=uploading_resume)]


class OnboardError(RuntimeError):
    """Onboarding failed in a way worth surfacing to the user."""


# ── location parsing (ported from setup-profile.mjs) ───────────────────────

def parse_locations(text: str) -> list[str]:
    """Split a comma-separated location string, keeping "City, ST" pairs whole.

    "US Remote, Dallas, TX, Fort Worth, TX" -> ["US Remote", "Dallas, TX", "Fort Worth, TX"]
    """
    if not text:
        return []
    parts = [p.strip() for p in text.split(",") if p.strip()]
    out: list[str] = []
    i = 0
    while i < len(parts):
        cur = parts[i]
        nxt = parts[i + 1] if i + 1 < len(parts) else None
        if nxt and re.fullmatch(r"[A-Z]{2}", nxt):
            out.append(f"{cur}, {nxt}")
            i += 2
        else:
            out.append(cur)
            i += 1
    return out


def infer_country(location: str) -> str:
    """Best-effort JobSpy `country_indeed` from a free-text location."""
    m = re.search(r",\s*([A-Z]{2})\s*$", location)
    if m:
        if m.group(1) in _US_STATES:
            return "USA"
        if m.group(1) in _CA_PROVINCES:
            return "Canada"
    if re.search(r"\b(us|usa|united states|america)\b", location, re.I):
        return "USA"
    if re.search(r"\bcanad(a|ian)\b", location, re.I):
        return "Canada"
    if re.search(r"\b(uk|united kingdom|britain|england|scotland|wales)\b", location, re.I):
        return "UK"
    if re.search(r"\baustralia\b", location, re.I):
        return "Australia"
    return "USA"


def infer_remote_location(country: str) -> str:
    return {
        "Canada": "Canada",
        "UK": "United Kingdom",
        "Australia": "Australia",
    }.get(country, "United States")


def _split_csv(value) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if not value:
        return []
    return [p.strip() for p in str(value).split(",") if p.strip()]


def portfolio_urls(form: dict) -> list[str]:
    """Portfolio/proof-point URLs from the onboarding form: the `portfolio`
    field (CSV string or list) plus the GitHub URL. Used to fetch README context
    for article-digest generation — kept here so form-field mapping stays in one
    place rather than re-parsed in the HTTP layer."""
    urls = _split_csv(form.get("portfolio"))
    gh_url = (form.get("github") or "").strip()
    if gh_url:
        urls.append(gh_url)
    return urls


# ── form -> --from-json payload ────────────────────────────────────────────

def build_onboarding_json(form: dict, resume_text: str, resume_markdown: str = "", *,
                          keep_guidance_file: bool = False) -> dict:
    """Map the flat web form into the structure setup-profile.mjs --from-json
    expects. Empty fields are left for the node side to default.

    `resume_markdown` is the résumé as written when it is Markdown. It rides
    beside the extracted text rather than replacing it: the generator seeds
    career-ops/cv.md from the Markdown itself — it already IS a Markdown CV, and
    rebuilding one from plain text would lose every bullet and bold — while the
    contact autofill and the narrative defaults keep reading plain text."""
    distance = int(form.get("distance") or 50)
    entries = []
    for raw in parse_locations(form.get("locations", "")):
        is_remote = bool(_REMOTE_RE.search(raw))
        country = infer_country(raw)
        entry = {
            "raw": raw,
            "isRemote": is_remote,
            "country": country,
            "location": infer_remote_location(country) if is_remote else raw,
        }
        if not is_remote:
            entry["distance"] = distance
        entries.append(entry)
    if not entries:
        entries = [{"raw": "United States", "isRemote": True,
                    "location": "United States", "country": "USA"}]

    flexibility_pref = form.get("location_flexibility") or "Remote preferred"
    # Home country for work-auth defaults — derived from the candidate's own
    # locations rather than assuming the US, so a non-US user gets sane defaults.
    home_country = infer_remote_location(entries[0]["country"])
    payload = {
        "resumeText": resume_text,
        "info": {
            "name": form.get("name") or "Your Name",
            "email": form.get("email") or "",
            "phone": form.get("phone") or "",
            "location": form.get("location") or "",
            # Full mailing address (optional) for apply forms that require a street
            # (Workday/iCIMS); setup-profile.mjs writes these into location.*.
            "street": form.get("street") or "",
            "state": form.get("state") or "",
            "postalCode": form.get("postal_code") or "",
            # Free-text resume-tailoring guidance -> career-ops/config/tailoring.md
            # (pipeline/tailoring_guidance.py). Sent blank included — the box is
            # always on screen, so a blank one is an answer and the generator
            # removes the file for it — except over a file that could not be
            # read (`keep_guidance_file`): a blank box there means "we could not
            # show it", and leaving the field out leaves the file alone.
            **({} if keep_guidance_file and not (form.get("tailoring_instructions") or "").strip()
               else {"tailoringInstructions": form.get("tailoring_instructions") or ""}),
            "linkedin": form.get("linkedin") or "",
            "github": form.get("github") or "",
            "portfolio_url": form.get("website") or "",
            "country": home_country,
            # Work authorization (country-neutral — drives the eligibility
            # pre-filter and apply-time screening answers). Blank fields fall
            # back to home-country defaults on the node side.
            "citizenship": form.get("citizenship") or "",
            "workAuthRegions": _split_csv(form.get("work_auth_regions")),
            "requiresSponsorship": str(form.get("requires_sponsorship") or "").lower() == "yes",
            "workPermitType": form.get("work_permit_type") or "",
            "eligibleCountries": _split_csv(form.get("eligible_countries")),
        },
        "criteria": {
            "targetRoles": _split_csv(form.get("target_roles")),
            "negativeRoles": _split_csv(form.get("negative_roles")),
            "compensationTarget": form.get("comp_target") or "$130K-170K",
            "compensationMin": form.get("comp_min") or "$110K",
            "locationFlexibility": flexibility_pref,
        },
        "searchSettings": {
            "locations": entries,
            "hoursOld": int(form.get("hours_old") or 24),
            "resultsWanted": int(form.get("results_wanted") or 100),
            # Filter, don't just default: a stale saved wizard state (or
            # hand-crafted POST) may still carry retired boards.
            "sites": keep_supported(_split_csv(form.get("sites"))) or list(SUPPORTED_SITES),
            "includeEasyApply": bool(form.get("include_easy_apply")),
            # Only when the form asked: a page opened before the box existed
            # must not switch off a Map someone turned on by hand.
            **({"careerOpsMap": form["career_ops_map"] is True} if "career_ops_map" in form else {}),
        },
        "narrative": {
            "headline": form.get("headline") or "",
            "exitStory": form.get("exit_story") or "",
            "dealBreakers": _split_csv(form.get("deal_breakers")),
            "locationPolicy": {
                "preferred": flexibility_pref,
                "flexibility": form.get("flexibility") or "Flexible for right opportunity",
            },
            "portfolio": _split_csv(form.get("portfolio")),
        },
    }
    if resume_markdown.strip():
        payload["resumeMarkdown"] = resume_markdown
    return payload


# ── resume text extraction ─────────────────────────────────────────────────

def parse_resume_info(text: str) -> dict:
    """Best-effort extraction of contact details from resume text, to autofill
    the onboarding 'About' step. Mirrors setup-profile.mjs's parseResumeInfo.
    Every field may be None; the user reviews/edits before submitting."""
    info = {"name": None, "email": None, "phone": None, "location": None,
            "linkedin": None, "github": None, "website": None}

    m = re.search(r"[a-zA-Z0-9._-]+@[a-zA-Z0-9._-]+\.[a-zA-Z0-9_-]+", text)
    if m:
        info["email"] = m.group(0)

    m = re.search(r"\+?1?\s*\(?(\d{3})\)?\s*[-.\s]?(\d{3})[-.\s]?(\d{4})", text)
    if m:
        info["phone"] = f"+1 ({m.group(1)}) {m.group(2)}-{m.group(3)}"

    m = re.search(r"linkedin\.com/in/([a-zA-Z0-9-]+)", text, re.I)
    if m:
        info["linkedin"] = f"linkedin.com/in/{m.group(1)}"

    m = re.search(r"github\.com/([a-zA-Z0-9-]+)", text, re.I)
    if m:
        info["github"] = f"github.com/{m.group(1)}"

    # City, ST (e.g. "Dallas, TX") — the first such pair.
    m = re.search(r"([A-Z][a-z]+(?:\s[A-Z][a-z]+)*,\s*[A-Z]{2})\b", text)
    if m:
        info["location"] = m.group(1)

    # Website / portfolio: first http(s) URL that isn't linkedin/github.
    for um in re.finditer(r"https?://[^\s|)\]]+", text):
        url = um.group(0).rstrip(".,);")
        if "linkedin.com" not in url.lower() and "github.com" not in url.lower():
            info["website"] = url
            break

    # Name: the first non-empty line, if it looks like a name (short, no @).
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if first_line and len(first_line) < 100 and "@" not in first_line:
        info["name"] = first_line

    return info


def extract_resume_text(data: bytes, filename: str) -> str:
    """Extract text from an uploaded resume, dispatching on the upload's filename
    suffix (Markdown/PDF/DOCX/ODT). Delegates to pipeline.resume_text so the UI
    and the keyword-scoring filter share one extraction implementation. Raises
    ValueError for an unsupported format."""
    from pipeline import resume_text

    return resume_text.extract_resume_bytes(data, filename)


# The wizard's "Import from file" for the tailoring guidance. The text is
# trusted prompt text in every tailoring call from then on, so it is capped —
# a 30-page document pasted into every prompt is a cost, not guidance — and it
# goes into the textarea for the person to review and edit before Save, never
# straight to disk. The byte cap is checked as the body arrives, before any
# extraction runs.
GUIDANCE_IMPORT_MAX_CHARS = 8_000
GUIDANCE_IMPORT_MAX_BYTES = 5 * 1024 * 1024
# A résumé upload, to the wizard's parse (which reads it as it arrives and
# refuses past this) and to the Save. Below the hosted proxy's 10 MB body
# limit on purpose, so the person meets this sentence rather than its HTML
# page; served to the page in /api/onboard/load-config.
RESUME_UPLOAD_MAX_BYTES = 5 * 1024 * 1024


def import_guidance_text(data: bytes, filename: str) -> dict:
    """The tailoring-guidance text in an uploaded document, capped at
    GUIDANCE_IMPORT_MAX_CHARS: {"text", "truncated", "chars" (the full length),
    "limit"}. A cut lands on the last whitespace before the cap when there is
    one, so the textarea does not end mid-word. Raises ValueError for an
    unsupported format or undecodable text."""
    from pipeline import resume_text

    text = resume_text.extract_document_bytes(data, filename)
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    total = len(text)
    truncated = total > GUIDANCE_IMPORT_MAX_CHARS
    if truncated:
        cut = text[:GUIDANCE_IMPORT_MAX_CHARS]
        space = max(cut.rfind(" "), cut.rfind("\n"))
        text = (cut[:space] if space > GUIDANCE_IMPORT_MAX_CHARS // 2 else cut).rstrip()
    return {"text": text, "truncated": truncated, "chars": total,
            "limit": GUIDANCE_IMPORT_MAX_CHARS}


# ── a Markdown résumé, as written ────────────────────────────────────────────

def markdown_resume(path) -> str:
    """The résumé as written when `path` is a Markdown résumé on disk, else "" —
    what career-ops' cv.md is seeded from, so a Save keeps the structure the
    person wrote rather than rebuilding cv.md from the extracted plain text."""
    from pipeline import resume_text

    path = Path(path)
    if path.suffix.lower() not in resume_text.MARKDOWN_SUFFIXES or not path.is_file():
        return ""
    try:
        return resume_text.decode_text(path.read_bytes(), path.name)
    except (OSError, ValueError) as e:
        print(f"[onboard] could not re-read {path.name} ({e}); "
              "cv.md is built from the extracted text")
        return ""


# ── generation + collection ────────────────────────────────────────────────

def run_generation(root: Path, payload: dict, timeout: int = 120) -> dict:
    """Write the payload to a temp file and run setup-profile.mjs --from-json.
    Returns the parsed result line ({ok, profileFile, ..., warnings}); `warnings`
    are sentences about the résumé's cv.md, for the person."""
    fd, tmp = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        try:
            # On node_env, as every node child of the server is: setup-profile.mjs
            # --from-json starts no AI CLI and calls no provider, so it needs no
            # key, and on a hosted board this runs for the person's own request
            # beside the board's GitHub token.
            r = subprocess.run(
                ["node", str(_SCRIPT), "--from-json", tmp],
                cwd=str(root), capture_output=True, timeout=timeout,
                encoding="utf-8", errors="replace",   # node's, whatever Windows' is
                env=node_env(),
            )
        except FileNotFoundError:
            raise OnboardError(
                "node not found. Install Node.js (https://nodejs.org) to generate "
                "your profile."
            )
        except subprocess.TimeoutExpired:
            raise OnboardError(f"profile generation timed out after {timeout}s")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if r.returncode != 0:
        raise OnboardError(
            "profile generation failed: " + ((r.stderr or r.stdout or "").strip() or "unknown error")
        )
    # The script prints a final JSON result line; tolerate extra log lines above it.
    for line in reversed(r.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                break
    return {"ok": True}


def _profile_master_blob() -> str:
    """PROFILE.md as PROFILE_MASTER_B64 would carry it, "" without one. Read
    through resolve_profile_md: it lives at HANDOFF_OUT_DIR, not under root."""
    from pipeline.handoff import resolve_profile_md
    master = resolve_profile_md()
    return base64.b64encode(master.encode("utf-8")).decode("ascii")


def profile_master_too_big() -> bool:
    """Whether PROFILE.md is more than a repository secret holds, so
    collect_secret_blobs left it out."""
    return len(_profile_master_blob()) > PROFILE_MASTER_MAX_B64


def collect_secret_blobs(root: Path) -> dict[str, str]:
    """Read the generated artifacts and return {SECRET_NAME: base64}. Raises if a
    required artifact is missing (generation didn't produce it)."""
    blobs: dict[str, str] = {}
    for secret, rel in SECRET_FILES.items():
        p = root / rel
        if p.exists():
            blobs[secret] = base64.b64encode(p.read_bytes()).decode("ascii")
        elif secret in REQUIRED_SECRETS:
            raise OnboardError(f"expected generated file {rel} was not produced")

    # PROFILE_MASTER_B64: the browser agent's living PROFILE.md, so the cloud
    # evaluator scores against the same master as local eval. Optional: a user
    # who hasn't grown one yet just ships the seeds.
    if blob := _profile_master_blob():
        if len(blob) <= PROFILE_MASTER_MAX_B64:
            blobs["PROFILE_MASTER_B64"] = blob
        else:
            print(f"[onboard] PROFILE.md too large to sync as a secret "
                  f"({len(blob) // 1024} KB base64 > {PROFILE_MASTER_MAX_B64 // 1024} KB cap) — "
                  f"cloud eval will use the seed profile; trim PROFILE.md to sync it.")
    return blobs
