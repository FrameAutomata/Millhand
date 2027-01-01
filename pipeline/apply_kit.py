"""The apply kit: what a person needs to apply to one tracker row by hand.

For one row: the posting's link; a résumé — tailored to the role, or their own
labelled "not tailored" with the reason; a cover letter, as text; the standing
answers their profile records, then a fixed line saying self-identification is
theirs to answer on the form; and the out-of-area warning when the role needs
them somewhere they have not said they can work. Above those, what helps them
decide: the pay, why it fits and the biggest concern, out of the role's
evaluation (report_facts), a warning when a recruiter names no employer
(apply_mode), and the employer's own posting when it is certainly the same job
(employer_posting). They apply with it themselves;
marking the row Applied is the board's ordinary status write. The local page
and a hosted board's owner reach it through pipeline/app/server.py's kit
routes, and the per-role hand-off prompt names the same files
(`current_files`).

One decision about what a kit is, here, so the page, the routes and the prompt
cannot disagree — made of the generators that already exist rather than a third
résumé path: the résumé is resume_content's (built from PROFILE.md, fitted to
one page), the letter cover_letters', and both live in the posting's kit folder
(pipeline/kit_files.py).

What is spent follows the tailoring line (`tailor_line`, the one
`--handoff-tailor` tailors by too): a role scored below it, or one the evaluator
decided to Skip, gets neither a tailored résumé nor a letter — both are paid
for, and a Skip is the evaluation saying not to apply — unless the person asks
anyway (`tailor_below_line`), which unlocks both.

Two readers. `kit_state` reads what is on disk for the page and changes
nothing: no bootstrap, render, fetch or call. `build` does the work in named
steps, each failing on its own with a sentence a person can act on — said for
a hosted board's owner when `hosted`, who has no terminal and no server paths —
while the provider's own text goes to the server's log only. What a build
could not do is recorded in kit.json as a code and worded by `kit_state` when
the kit is read, so a note is said for whoever reads it and goes when its
cause does. `would_spend` is the build's plan asked in advance, which is what
the kit route refuses a missing key or profile on. FastAPI-free.
"""
from __future__ import annotations

import contextlib
import datetime
import os
import re
from pathlib import Path

from pipeline import (
    ai_check, apply_mode, cover_letters, employer_posting, form_answers, handoff, kit_files, net_guard, never_apply,
    report_facts, resume_content, resume_tailor, search_config,
)
from pipeline._batch_common import (
    APPLY_MIN_SCORE, STANDING_ANSWERS_HEADING, env_float, profile_master_for_prompt,
    read_text, redact_profile_master, resolve_report,
)
from pipeline.career_ops_map import areas
from pipeline.role_select import job_for_row


def tailor_line() -> float:
    """The score a role must reach for a tailored résumé and a cover letter:
    APPLY_TAILOR_MIN_SCORE, else APPLY_MIN_SCORE. The work-order's
    `--handoff-tailor` reads it here too (handoff.run)."""
    return env_float("APPLY_TAILOR_MIN_SCORE", APPLY_MIN_SCORE)


# ── standing answers ─────────────────────────────────────────────────────────

# Appended by code, never read from the profile: self-identification answers are
# not stored anywhere (#227), and the seed's own line about them is dropped by
# the redactor on the way here (it names the protected characteristics). So a
# kit always says it, whatever the profile holds.
SELF_ID_LABEL = "Self-identification"
SELF_ID_LINE = ("Self-identification questions (gender, race or ethnicity, veteran status, "
                "disability) are yours to answer on the form; they are never stored here.")

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_ANSWER_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\*\*|__)(?P<label>[^*_\n]+?):?(?:\*\*|__)"
                        r":?\s*(?P<value>.*)$")
_LIST_MARK_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_STANDING = STANDING_ANSWERS_HEADING.casefold()


def profile_path() -> Path:
    """The PROFILE.md the résumé build reads (resume_content.build_resume, from
    the handoff folder), so a kit's answers and its résumé come from one
    profile — not resolve_profile_md's career-ops fallback, which the build
    does not read."""
    return handoff.default_out_dir() / handoff.HANDOFF_PROFILE


def standing_answers(path) -> list[dict]:
    """The profile's Standing answers, as [{label, value}], then the
    self-identification line (SELF_ID_LABEL, SELF_ID_LINE), always last.

    Read through `profile_master_for_prompt`, the redacted read: these are shown
    to the person and copied into forms, and a profile seeded before #165, or
    grown by an agent, can still hold a self-ID answer, which the redactor drops
    from this section whatever its label. A `- **Label:** value` bullet is an
    answer; any other line is kept as one without a label, and an indented
    line continues the answer above it. The seed's opening instruction
    (handoff.STANDING_ANSWERS_INTRO) is not an answer, and nor is a prompt it
    writes where profile.yml holds none (handoff.STANDING_ANSWER_PROMPTS) —
    "(add a target range)" with a Copy button beside it would be pasted into a
    form. A profile without the section has none, and only the self-ID line
    comes back."""
    return _answers_in(profile_master_for_prompt(path))


def kit_answers(career_ops) -> list[dict]:
    """standing_answers for the kit's page: the PROFILE.md a build would read
    (`profile_path`), as the build would leave it — before the first build has
    seeded the handoff folder, the seed it would write from the CV and
    profile.yml (handoff.profile_master_after_bootstrap) — read, nothing
    written. Without that, a copy set up by setup-profile.mjs or by hand was
    told it had no answers while profile.yml held them, until a build ran."""
    return _answers_in(redact_profile_master(handoff.profile_master_after_bootstrap(
        profile_path().parent, career_ops=career_ops)))


def _answers_in(profile_text: str) -> list[dict]:
    """standing_answers' parse, over a profile already redacted."""
    answers: list[dict] = []
    level = None
    fence = False
    for line in profile_text.splitlines():
        if _FENCE_RE.match(line):
            fence = not fence
            continue
        heading = None if fence else _HEADING_RE.match(line)
        if heading:
            depth = len(heading.group(1))
            if level is not None and depth <= level:
                break
            if level is None and heading.group(2).casefold().startswith(_STANDING):
                level = depth
            continue
        stripped = line.strip()
        if level is None or not stripped or stripped == handoff.STANDING_ANSWERS_INTRO:
            continue
        if m := _ANSWER_RE.match(line):
            answers.append({"label": m["label"].strip(), "value": m["value"].strip()})
        elif line[:1].isspace() and answers and not _LIST_MARK_RE.match(line):
            answers[-1]["value"] = f"{answers[-1]['value']} {stripped}".strip()
        else:
            answers.append({"label": "", "value": _LIST_MARK_RE.sub("", stripped)})
    answers = [a for a in answers if a["value"] not in handoff.STANDING_ANSWER_PROMPTS]
    answers.append({"label": SELF_ID_LABEL, "value": SELF_ID_LINE})
    return answers


# ── what the page is told ────────────────────────────────────────────────────

STALE_RESUME = ("Tailored before your profile or tailoring preferences last changed — "
                "build the kit again for a current one.")
STALE_COVER = ("Written before your profile or this role's evaluation last changed — build the "
               "kit again for a current one.")
STALE_BLIND = ("Written before this role's job description reached this board — build the kit "
               "again to use it.")
NOT_BUILT_RESUME = "Build the kit to tailor a résumé for this role."
NOT_BUILT_COVER = "Build the kit to write a cover letter for this role."
SKIP_NOTE = ("The evaluation decided this role is a skip, so no résumé is tailored and no "
             "cover letter written for it. Use Tailor anyway if you want them — that uses "
             "your AI key.")
NO_ANSWERS = ("Your profile has no standing answers yet — ⚙ Setup's work authorization, pay "
              "and location answers fill them in.")
# jd_source for a build that found no description and used the report alone,
# and kit.json's resume_from / cover_from for a part written that way.
JD_REPORT = "report"
# kit.json's cover_why: the AI wrote no letter. A code, as resume_why is
# resume_content's, so the sentence is chosen when the kit is read.
COVER_CALL_FAILED = "call failed"

_HOSTED_NO_PDF = ("This server can't make résumé PDFs yet, so no résumé was tailored. Ask "
                  "whoever runs this server.")
_HOSTED_ASK = " If it keeps happening, ask whoever runs this server."
_COVER_FAILED = ("The AI couldn't write the cover letter this time — build the kit again in a "
                 "few minutes.")
_HOSTED_MD_NO_PDF = ("Your résumé is a Markdown file, and this server can't turn it into a PDF "
                     "yet, so the kit has no résumé file. Ask whoever runs this server.")
# Both at once — no tailored résumé and no PDF of a Markdown one, for the one
# reason — said once.
_HOSTED_NO_PDF_AT_ALL = ("This server can't make PDFs yet, so the kit has no résumé file: none "
                         "could be tailored, and yours is a Markdown file. Ask whoever runs "
                         "this server.")
_HOSTED_MD_EXPORT = ("Your résumé is a Markdown file this server can't turn into a PDF yet, so "
                     "the kit offers the PDF or Word copy uploaded beside it — check it says "
                     "the same.")
_EXPORT = "the kit offers the PDF or Word copy beside it — check it says the same."
_MD_NOT_YET = ("Your résumé is a Markdown file that hasn't been made into a PDF yet — building "
               "the kit makes one.")
_MD_NOT_YET_EXPORT = ("Your résumé is a Markdown file that hasn't been made into a PDF yet, so "
                      + _EXPORT)
_MD_FAILED = {
    True: ("Your résumé is a Markdown file, and it couldn't be made into a PDF, so the kit has "
           "no résumé file — build the kit again, and if it keeps happening, ask whoever runs "
           "this server."),
    False: ("Your résumé is a Markdown file, and it couldn't be made into a PDF, so the kit has "
            "no résumé file — the terminal running the UI says why."),
}
_MD_FAILED_EXPORT = ("Your résumé is a Markdown file, and it couldn't be made into a PDF, so "
                     + _EXPORT)
_NO_RESUME = {
    True: "There's no résumé file on this board yet — upload yours in ⚙ Setup.",
    False: ("No résumé file was found in resumes/ — put yours there (PDF, DOCX or Markdown), "
            "or upload it in ⚙ Setup."),
}
_RENDER_TOOLS = (resume_content.NO_SOFFICE, resume_content.NO_PDF_TOOLS)
# What this machine lacks to make a PDF, and its fix — said to the person at
# it; a hosted owner is told to ask instead.
_LOCAL_TOOLS = {
    resume_content.NO_SOFFICE: ("LibreOffice isn't installed", "install it"),
    resume_content.NO_PDF_TOOLS: ("python-docx or pdfplumber isn't installed",
                                  "run ./setup.sh again"),
}


def _below_note(score, line: float) -> str:
    said = f"scored {score:.1f}" if isinstance(score, (int, float)) else "has no score"
    return (f"This role {said}, below {line:g} — the line for a tailored résumé and a cover "
            "letter. Use Tailor anyway if you want them — that uses your AI key.")


def report_only_note(resume: bool, cover: bool) -> str:
    """Said when the parts named were written with no job description, from
    the role's evaluation alone — only those, so a kit whose résumé could not
    be made does not claim one was written. "" when neither was."""
    parts = [name for name, made in (("the résumé", resume), ("the cover letter", cover)) if made]
    if not parts:
        return ""
    return (f"No job description could be read for this role, so {' and '.join(parts)} "
            f"{'were' if len(parts) > 1 else 'was'} written from its evaluation alone.")


def _current_why(why: str) -> str:
    """kit.json's resume_why as it stands now. A missing render tool is asked
    about again, so once LibreOffice (or python-docx, pdfplumber) is installed
    the kit stops saying the server can't make a résumé, and the page's
    "Build what's missing" is all that remains; any other reason stands until
    the next build."""
    return resume_content.render_tools_missing() if why in _RENDER_TOOLS else why


def unusable(co: Path, key: str) -> str:
    """When this kit was last built, if it has no tailored résumé because what the AI wrote
    couldn't be used, though it did answer. Else ""."""
    kit = kit_files.read_kit_json(Path(co) / kit_files.KITS_DIR / key)
    why = str(kit.get("resume_why") or "")
    return str(kit.get("built_at") or "?") if why == resume_content.NOT_JSON or why.startswith(resume_content.SPILLED) else ""


def _resume_failed(why: str, *, hosted: bool) -> str:
    """resume_content.build_resume's reason, said for the person: why no
    résumé was tailored and what to do. What the kit offers instead is the
    page's label, or _base_status's sentence when it has nothing."""
    if why in _RENDER_TOOLS:
        if hosted:
            return _HOSTED_NO_PDF
        missing, fix = _LOCAL_TOOLS[why]
        return f"{missing}, so no résumé was tailored — {fix}, then build the kit again."
    if why == resume_content.NO_PROFILE:
        return "Your profile has nothing to build a résumé from yet, so no résumé was tailored."
    if why == resume_content.NOT_JSON:
        return "The AI's answer couldn't be made into a résumé — build the kit again to retry."
    if why.startswith(resume_content.SPILLED):
        return ("The tailored résumé came out longer than one page, so it wasn't kept — build "
                "the kit again to retry.")
    if why == resume_content.RENDER_FAILED:
        return ("The tailored résumé couldn't be made into a PDF — build the kit again."
                + (_HOSTED_ASK if hosted else " The terminal running the UI says why."))
    return ("The AI couldn't tailor your résumé this time — build the kit again in a few "
            "minutes." + (_HOSTED_ASK if hosted else ""))


def _untailored_note(why: str, base_note: str, *, hosted: bool) -> str:
    """What a kit without a tailored résumé says about it: why none was made
    (`why`, as it stands now), then what is offered instead (`base_note`)."""
    if hosted and why in _RENDER_TOOLS and base_note == _HOSTED_MD_NO_PDF:
        return _HOSTED_NO_PDF_AT_ALL
    return " ".join(n for n in (_resume_failed(why, hosted=hosted) if why else "", base_note) if n)


def _cover_failed(why: str, *, hosted: bool) -> str:
    return (_COVER_FAILED + (_HOSTED_ASK if hosted else "")) if why else ""


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(Path(root).resolve())
    except OSError:
        return False


def _upload(root: Path, *, hosted: bool) -> Path | None:
    """The person's own résumé file as a form takes it (upload_resume_path),
    read and nothing else. On a hosted board only one inside the checkout:
    RESUME_PATH may name any file on the server's disk."""
    from pipeline.resume_text import upload_resume_path
    path = upload_resume_path(os.environ.get("RESUME_PATH", ""), root)
    if path is not None and hosted and not _inside(path, root):
        return None
    return path


def _resume_on_file(root: Path, *, hosted: bool) -> bool:
    """Is there a résumé of the person's own that a form takes, or a Markdown one, which
    is made into one when it is needed?"""
    from pipeline.resume_text import resolve_resume_path
    path = resolve_resume_path(os.environ.get("RESUME_PATH", ""), root)
    return _upload(root, hosted=hosted) is not None or bool(path and path.is_file() and (not hosted or _inside(path, root)))


def _base_status(root: Path, *, hosted: bool, failed: bool) -> tuple[Path | None, str]:
    """The person's own résumé as a kit offers it now, and what to say about
    it: read, nothing rendered, so a note goes when its cause does (a résumé
    uploaded since, LibreOffice installed since). A Markdown résumé is offered
    as the PDF made from it as it stands, which a build makes when it can
    (_render_base); until then the PDF or Word copy beside it, or nothing.
    `failed` is kit.json's base_failed: the last build tried that render, with
    the tools for it, and it failed. A hosted owner hears no server paths and
    no install steps."""
    from pipeline.resume_text import MARKDOWN_SUFFIXES, rendered_resume_pdf, resolve_resume_path
    path = _upload(root, hosted=hosted)
    src = resolve_resume_path(os.environ.get("RESUME_PATH", ""), root)
    if (src.suffix.lower() not in MARKDOWN_SUFFIXES or not src.is_file()
            or rendered_resume_pdf(root, src)):
        return path, ("" if path is not None else _NO_RESUME[hosted])
    missing = resume_content.render_tools_missing()
    if missing and hosted:
        return path, (_HOSTED_MD_NO_PDF if path is None else _HOSTED_MD_EXPORT)
    if missing:
        what, fix = _LOCAL_TOOLS[missing]
        head = f"Your résumé is a Markdown file and {what}, so no PDF can be made of it"
        return path, (f"{head} and the kit has no résumé file — {fix}, then build the kit again."
                      if path is None else f"{head}; {_EXPORT}")
    if failed:
        return path, _MD_FAILED[hosted] if path is None else _MD_FAILED_EXPORT
    return path, _MD_NOT_YET if path is None else _MD_NOT_YET_EXPORT


def _render_base(root: Path) -> bool:
    """Bring a Markdown résumé's PDF up to date (resume_markdown.ensure_base_pdf),
    for a kit without a tailored one. True when that was tried with the tools
    for it and failed — kit.json's base_failed; the failure's own words, which
    name files on this disk, go to the log."""
    from pipeline import resume_markdown
    from pipeline.resume_text import resolve_resume_path
    warning = resume_markdown.ensure_base_pdf(
        root, resolve_resume_path(os.environ.get("RESUME_PATH", ""), root))
    if warning:
        print(f"[kit] {warning}")
    return bool(warning) and not resume_content.render_tools_missing()


def _below(row: dict, line: float) -> bool:
    score = row.get("score_value")
    return score is None or score < line


def _report(co: Path, job) -> str:
    """The text of the row's own report, "" with none here."""
    path = (resolve_report(co, job.report_path, num_text=job.report_num, company=job.company)
            if job.report_path else None)
    return read_text(path) if path else ""


def _facts(co: Path, job) -> dict:
    """report_facts of the row's own report; every field blank with none here."""
    return report_facts.facts(_report(co, job))


def _employer(co: Path, job) -> dict:
    """What the kit says of the employer's own posting, from what was last
    found (employer_posting.saved, however old: `checked` is its date). `url`
    only for one confirmed to be the same job; `closed` when the employer's
    site says it is; `note` when a job list was found without this role, which
    may have been filled. {} when it was never looked up."""
    found = employer_posting.saved(co, job)
    if found is None:
        return {}
    return {"url": found.url if found.status == employer_posting.CONFIRMED else "",
            "closed": found.status == employer_posting.CLOSED,
            "note": found.reason if found.status == employer_posting.NOT_LISTED else "",
            "checked": found.checked[:10]}


def _ask_first(co: Path, job) -> str:
    """Why the person should find out who the employer is before applying
    (apply_mode.ask_first: a recruiter naming none, a contract role, or a barred
    employer named in the posting), or ""."""
    return apply_mode.ask_first(job.company, job.role, kit_files.read_jd(co, job.url, job.role), never_apply.listed())


def _logged(job) -> str:
    """A role in a log line: its kit's key, since a server's log is read by others."""
    return kit_files.kit_key(job.url, job.role)


def _look_up_employer(co: Path, job, *, public_only: bool, fetch: bool = False) -> None:
    """Find the employer's own posting and keep the answer in the kit
    (employer_posting.find; a recent one is reused). No AI. Best effort: a kit
    without it still has the posting. With `public_only` the posting's link is
    checked first, as a description fetch is. Without `fetch` nothing more is
    fetched for the description: a build has read it already if it can be."""
    try:
        if public_only:
            net_guard.check_url(job.url)
        passes = [p for p in search_config.load_search_config().get("searches") or []
                  if isinstance(p, dict)]
        employer_posting.find(co, [job], areas(passes), fetch=fetch, public_only=public_only)
    except Exception as exc:
        print(f"[kit] {_logged(job)}: the employer's posting was not looked up "
              f"({type(exc).__name__}: {exc})")


def _profile_text() -> str:
    """The profile every draft is made from and checked against."""
    return profile_master_for_prompt(profile_path())


def questions(career_ops, job) -> dict:
    """The form's questions and answers for the page (form_answers.view)."""
    return form_answers.view(career_ops, job, profile=_profile_text(),
                             urls=_form_links(Path(career_ops), job))


def _blind(co: Path, job, record: dict) -> tuple[bool, bool]:
    """(the résumé, the letter): written from the evaluation alone, though the kit
    has the job description now. The cloud daily's artifact brings one (artifact_jds)."""
    if not kit_files.read_jd(co, job.url, job.role):
        return False, False
    return record.get("resume_from") == JD_REPORT, record.get("cover_from") == JD_REPORT


def _questions_status(co: Path, job) -> str:
    return form_answers.status(co, job, profile=_profile_text(), urls=_form_links(co, job))


def _form_links(co: Path, job) -> list[str]:
    """The links whose form this role is applied to on: the employer's own
    posting when it is certainly this job, then the posting itself."""
    return [_employer(co, job).get("url") or "", job.url]


def current_files(career_ops, row) -> dict:
    """{"resume": Path | None, "cover": Path | None}: this row's tailored résumé
    and cover letter when its posting's kit holds current ones — the files the
    per-role hand-off prompt names. Read and nothing else."""
    job = job_for_row(row)
    if job is None:
        return {"resume": None, "cover": None}
    co = Path(career_ops)
    resume = resume_content.cached_resume(co, job, profile_dir=profile_path().parent)
    ready = cover_letters.letter_status(co, job)[0] == "ready"
    return {"resume": resume, "cover": cover_letters.letter_paths(co, job)[0] if ready else None}


def kit_state(career_ops, root, row, *, hosted: bool) -> dict:
    """What the page shows for one row's kit, read from disk and nothing else.
    ValueError when the row names no posting. See the server's summary of the
    shape; every file is offered by a URL on its kit key, never by a path.

    Every note is worded here, at read time, from what kit.json records (a
    reason code, never a sentence) and what is on disk now — so it is said for
    whoever reads it, and goes when its cause does."""
    co, root = Path(career_ops), Path(root)
    job = job_for_row(row)
    if job is None:
        raise ValueError("an apply kit needs the posting's link")
    key = kit_files.kit_key(job.url, job.role)
    folder = co / kit_files.KITS_DIR / key
    record = kit_files.read_kit_json(folder)
    have_folder = folder.is_dir()
    line = tailor_line()
    score, skip = row.get("score_value"), bool(row.get("skip_decided"))
    below = _below(row, line)
    held_back = skip or below          # by the line, until the person says otherwise

    def url(kind: str) -> str:
        return f"/api/kit/file/{key}/{kind}"

    # A note says what the last build could not do; what the line holds back is
    # said once, in line_note, beside the Tailor anyway offer.
    state, _ = resume_content.resume_status(co, job, profile_dir=profile_path().parent)
    resume_blind, cover_blind = _blind(co, job, record)
    if state:
        resume = {"state": "stale" if resume_blind else state, "label": "Tailored résumé",
                  "note": STALE_RESUME if state == "stale" else STALE_BLIND if resume_blind else "",
                  "url": url("resume")}
    else:
        base, base_note = _base_status(root, hosted=hosted,
                                       failed=bool(record.get("base_failed")))
        note = (_untailored_note(_current_why(record.get("resume_why") or ""), base_note,
                                 hosted=hosted)
                or ("" if held_back else NOT_BUILT_RESUME))
        if base is not None:
            resume = {"state": "untailored", "label": "Your résumé (not tailored)", "note": note,
                      # Downloads are by kit key, so the kit's folder has to exist.
                      "url": url("base-resume") if have_folder else None}
        else:
            resume = {"state": "none", "label": "No résumé file", "note": note, "url": None}

    cover_state, text = cover_letters.letter_status(co, job)
    if cover_state:
        cover = {"state": "stale" if cover_blind else cover_state, "text": text,
                 "note": STALE_COVER if cover_state == "stale" else STALE_BLIND if cover_blind else "",
                 "url": url("cover")}
    else:
        cover = {"state": "none", "text": "",
                 "note": (_cover_failed(record.get("cover_why") or "", hosted=hosted)
                          or ("" if held_back else NOT_BUILT_COVER)),
                 "url": None}
    # Held back and still missing one of the two: what a Tailor anyway would make.
    line_note = ((SKIP_NOTE if skip else _below_note(score, line))
                 if held_back and not (state and cover_state) else "")

    answers = kit_answers(co)[:-1]      # the self-ID line is its own field
    return {
        "key": key,
        "built": bool(record),
        "built_at": record.get("built_at") or "",
        "company": job.company,
        "role": job.role,
        "posting_url": job.url,
        "score": score,
        "facts": _facts(co, job),
        "employer": _employer(co, job),
        "ask_first": _ask_first(co, job),
        "area": job.area,
        "skip_decided": skip,
        "easy_apply": bool(row.get("easy_apply")),
        "status": row.get("status", ""),
        "line": line,
        "below_line": below,
        "tailor_anyway": bool(line_note),
        "line_note": line_note,
        "resume": resume,
        "cover": cover,
        "questions": questions(co, job),
        "answers": answers,
        "answers_note": "" if answers else NO_ANSWERS,
        "self_id_note": SELF_ID_LINE,
        "jd_source": record.get("jd_source") or "",
        "jd_note": report_only_note(
            bool(state) and record.get("resume_from") == JD_REPORT and not resume_blind,
            bool(cover_state) and record.get("cover_from") == JD_REPORT and not cover_blind),
        "report_num": job.report_num,
    }


# ── building one ─────────────────────────────────────────────────────────────

# The steps a build reports, in order, as the page shows them.
STEP_PROFILE = "Reading your profile"
STEP_DESCRIPTION = "Reading the job description"
STEP_EMPLOYER = "Looking for the employer's own posting"
STEP_RESUME = "Getting your résumé ready"
STEP_COVER = "Writing your cover letter"
STEP_QUESTIONS = "Drafting answers to the form's questions"
STEP_CHECK = "Checking what was written against your profile"
STEP_SAVE = "Saving the kit"


def _metered(make, **lead):
    """(a caller built at its first request, what it spent). `make` is a
    module's `_resolve_caller`; the provider and model are resolved by the rule
    it builds by (batch_evaluate.resolve_provider_model), and every request
    sent is counted, so the spend line says what was paid for. Built lazily, so
    a kit whose files are all current calls nothing and needs no key."""
    from pipeline.batch_evaluate import resolve_provider_model
    spent = {"provider": "", "model": "", "calls": 0}
    built: list = []

    def sent() -> None:
        spent["calls"] += 1

    def call(system: str, user: str) -> str:
        if not built:
            spent["provider"], spent["model"] = resolve_provider_model(None, None, **lead)
            built.append(make(None, None, on_request=sent))
        return built[0](system, user)
    return call, spent


def _plan(co: Path, job, row: dict, *, profile_dir, force_resume: bool, force_cover: bool,
          tailor_below_line: bool) -> tuple[bool, bool, bool]:
    """(tailor the résumé, write the letter, draft answers to the form's
    questions): what a build makes — each part the line lets through (or the person asked for anyway) that is not
    current, or that `force_*` names. The one answer behind build and
    would_spend."""
    if (row.get("skip_decided") or _below(row, tailor_line())) and not tailor_below_line:
        return False, False, False
    resume_blind, cover_blind = _blind(
        co, job, kit_files.read_kit_json(kit_files.kit_dir(co, job.url, job.role)))
    resume = force_resume or resume_blind or resume_content.resume_status(
        co, job, profile_dir=profile_dir)[0] != "tailored"
    # The answers too: the description may say the employer wants none from an AI.
    return (resume, force_cover or cover_blind or cover_letters.letter_status(co, job)[0] != "ready",
            force_cover or resume_blind or cover_blind or _questions_status(co, job) != "ready")


def _file_entry(which: str, content: bytes) -> dict:
    """The kit's letter or tailored résumé as the check is asked about it."""
    return {"question": {"cover": "Cover letter", "resume": "Résumé"}[which], "answer": content}


def _unchecked(co: Path, job, row: dict, tailor_below_line: bool) -> list[tuple[str, dict]]:
    """What an AI wrote in this kit that the check has yet to be asked about, each with the
    part of the kit it is in: its drafts, and its letter and tailored résumé where current."""
    if (row.get("skip_decided") or _below(row, tailor_line())) and not tailor_below_line:
        return []
    folder, out = kit_files.kit_dir(co, job.url, job.role), [("answers", e) for e in form_answers.to_check(co, job)]
    with contextlib.suppress(OSError):           # gone meanwhile
        if cover_letters.letter_status(co, job)[0] == "ready":
            out.append(("cover", _file_entry("cover", (folder / kit_files.COVER_MD).read_bytes())))
        if resume_content.resume_status(co, job, profile_dir=profile_path().parent)[0] == "tailored":
            out.append(("resume", _file_entry("resume", (folder / kit_files.RESUME_PDF).read_bytes())))
    new = ai_check.unchecked(folder, [entry for _, entry in out], _profile_text())
    return [(part, entry) for part, entry in out if entry in new]


def unsound(career_ops, job, which: str, content: bytes) -> str:
    """Why this letter or tailored résumé of the kit's may not go unread, or ""."""
    return ai_check.doubt(kit_files.kit_dir(career_ops, job.url, job.role), _file_entry(which, content), _profile_text())


def due(career_ops, row, *, force_resume: bool = False, force_cover: bool = False,
        tailor_below_line: bool = False, check: bool = False) -> set[str]:
    """The parts of this row's kit ("resume", "cover", "answers") that a build would ask an
    AI for now: to write them, or with `check` to check them."""
    job = job_for_row(row)
    if job is None:
        return set()
    co = Path(career_ops)
    resume, cover, answers = _plan(co, job, row, profile_dir=profile_path().parent, force_resume=force_resume,
                                   force_cover=force_cover, tailor_below_line=tailor_below_line)
    parts = {"cover": cover, "answers": answers, "resume": resume and not resume_content.render_tools_missing()}
    return {part for part, missing in parts.items() if missing} | {
        part for part, _ in (_unchecked(co, job, row, tailor_below_line) if check else ())}


def would_spend(career_ops, row, **how) -> bool:
    """Whether building this row's kit now would call the AI: a letter to
    write, or a résumé to tailor on a machine that can render one
    (build_resume asks before it calls). The kit route refuses a blocking gap
    — no key, no profile — only when this is True: a kit that would spend
    nothing (all of it current, or a held-back role's own résumé and answers)
    needs no key, and with no profile its build stops at the first step with
    features.profile_gap's sentence. Read, nothing written; PROFILE.md as it
    is now. `how` is what the build would be given (`due`)."""
    return bool(due(career_ops, row, **how))


def build(career_ops, root, row, *, force_resume: bool = False, force_cover: bool = False,
          tailor_below_line: bool = False, hosted: bool = False, public_only: bool = False,
          check: bool = False, on_step=None, spend=None) -> dict:
    """Build one row's kit: {"built", "resume", "cover", "notes", "jd_source"}
    — whether the kit was saved (False only when the build stopped at the
    profile), what it now holds ("tailored"/"untailored"/"none",
    "ready"/"none") and the sentences kit_state says about it. Nothing
    personal: the page reads the kit itself through kit_state.

    Steps, each reported through `on_step(label)` as it starts: the profile
    (the handoff folder brought up to date, as a work-order build does; with no
    CV or profile at all the build stops there and nothing is spent — the
    sentence is features.profile_gap's); the description (only when something
    is to be written; one fetched is kept in the kit); the employer's own
    posting (_look_up_employer); the résumé; the cover letter; the form's
    questions with a draft for each (form_answers.make); then kit.json,
    written atomically, which records reasons as codes
    for kit_state to word. A current résumé or letter is kept unless
    `force_resume` / `force_cover` (`_plan`). `public_only` sends a fetch
    through net_guard (a hosted owner's). `spend(provider, model, calls)` is
    told what each AI caller sent, even when a step fails. `check` has a second
    call look over what was written, for an application that may go unread
    (pipeline/ai_check.py). ValueError when the row names no posting."""
    from pipeline.app import features

    co, root = Path(career_ops), Path(root)
    job = job_for_row(row)
    if job is None:
        raise ValueError("an apply kit needs the posting's link")
    step = on_step or (lambda label: None)
    out = {"built": False, "resume": "none", "cover": "none", "notes": [], "jd_source": ""}

    step(STEP_PROFILE)
    gap = features.profile_gap(co, hosted=hosted)
    if gap:
        out["notes"].append(gap.message)
        return out
    out_dir = handoff.default_out_dir()
    try:
        handoff.bootstrap_handoff_dir(out_dir, career_ops=co)
    except OSError as exc:
        print(f"[kit] could not prepare the handoff folder ({exc})")

    make_resume, make_cover, draft = _plan(co, job, row, profile_dir=out_dir,
                                           force_resume=force_resume, force_cover=force_cover,
                                           tailor_below_line=tailor_below_line)
    folder = kit_files.kit_dir(co, job.url, job.role)
    before = kit_files.read_kit_json(folder)
    jd_source = before.get("jd_source") or ""
    # Which description each part on disk was written from: carried over for a
    # part this build keeps, so the page names only parts actually written
    # from the evaluation alone.
    resume_from = before.get("resume_from") or ""
    cover_from = before.get("cover_from") or ""
    why = cover_why = ""
    base_failed = False
    resume_caller, resume_spent = _metered(resume_tailor._resolve_caller,
                                           **resume_tailor.TAILOR_LEAD)
    cover_caller, cover_spent = _metered(cover_letters._resolve_caller, **cover_letters.COVER_LEAD)
    try:
        jd = ""
        if make_resume or make_cover or draft:
            step(STEP_DESCRIPTION)
            jd, source = cover_letters.jd_for_job(co, None, job, public_only=public_only,
                                                  limit=None)
            if source == cover_letters.JD_FETCHED:
                # Kept whole: the second look reads all of it (#299).
                kit_files.save_jd(co, job.url, job.role, jd)
            jd = jd[:cover_letters._JD_MAX]
            jd_source = source or JD_REPORT

        step(STEP_EMPLOYER)
        _look_up_employer(co, job, public_only=public_only)

        step(STEP_RESUME)
        if make_resume:
            pdf, why = resume_content.build_resume(co, job, profile_dir=out_dir,
                                                   caller=resume_caller, jd_text=jd, force=True)
            if pdf is None:
                print(f"[kit] {_logged(job)}: no tailored résumé ({why})")
            else:
                resume_from = jd_source
        if resume_content.cached_resume(co, job, profile_dir=out_dir):
            out["resume"] = "tailored"
            why = ""
        else:
            base_failed = _render_base(root)
            base, _ = _base_status(root, hosted=hosted, failed=base_failed)
            out["resume"] = "untailored" if base is not None else "none"
        if not resume_content.resume_status(co, job, profile_dir=out_dir)[0]:
            resume_from = ""

        step(STEP_COVER)
        if make_cover:
            try:
                cover_letters.write_letter(co, job, caller=cover_caller, jd_text=jd)
                cover_from = jd_source
            except Exception as exc:
                cause = exc.__cause__
                print(f"[kit] {_logged(job)}: no cover letter ({exc}"
                      + (f": {type(cause).__name__}: {cause}" if cause else "") + ")")
                cover_why = COVER_CALL_FAILED
        if cover_letters.current_letter(co, job):
            out["cover"] = "ready"
        if not cover_letters.letter_status(co, job)[0]:
            cover_from = ""

        # Asked again now that the employer's form may have been found. Read again too
        # for a role held back from anything that costs: a form's published questions
        # are free, and its contact details too.
        if draft or _questions_status(co, job) != "ready":
            step(STEP_QUESTIONS)
            held = (row.get("skip_decided") or _below(row, tailor_line())) and not tailor_below_line
            form_answers.make(co, job, urls=_form_links(co, job), profile=_profile_text(),
                              jd=jd or kit_files.read_jd(co, job.url, job.role)[:cover_letters._JD_MAX],
                              caller=None if held else cover_caller, unread=check)
        if check and (new := _unchecked(co, job, row, tailor_below_line)):
            step(STEP_CHECK)
            ai_check.check(folder, [entry for _, entry in new], _profile_text(), job, cover_caller)
    finally:
        if spend is not None:
            for spent in (resume_spent, cover_spent):
                if spent["calls"]:
                    spend(spent["provider"], spent["model"], spent["calls"])

    step(STEP_SAVE)
    out["jd_source"] = jd_source
    record = {
        "key": folder.name,
        "url": job.url,
        "company": job.company,
        "role": job.role,
        "report_num": job.report_num,
        "built_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "jd_source": jd_source,
        "resume": out["resume"],
        "resume_why": why,
        "resume_from": resume_from,
        "base_failed": base_failed,
        "cover": out["cover"],
        "cover_why": cover_why,
        "cover_from": cover_from,
    }
    kit_files.write_kit_json(folder, record)
    out["built"] = True
    # The sentences kit_state words from that record — the same ones, so the
    # page can tell what it already shows from what it must say.
    resume_note = ("" if out["resume"] == "tailored" else _untailored_note(
        _current_why(why), _base_status(root, hosted=hosted, failed=base_failed)[1],
        hosted=hosted))
    jd_note = report_only_note(resume_from == JD_REPORT, cover_from == JD_REPORT)
    out["notes"] = [n for n in (resume_note, _cover_failed(cover_why, hosted=hosted), jd_note) if n]
    held_back = bool(row.get("skip_decided")) or _below(row, tailor_line())
    if held_back and not tailor_below_line and out["resume"] != "tailored":
        out["notes"].insert(0, SKIP_NOTE if row.get("skip_decided")
                            else _below_note(row.get("score_value"), tailor_line()))
    return out


# ── downloads ────────────────────────────────────────────────────────────────

# What each download is sent as. The letter is the text a form's box takes, so
# it is a .txt whatever its name on disk; the person's own résumé by its suffix.
_BASE_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".odt": "application/vnd.oasis.opendocument.text",
}
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
KINDS = ("resume", "cover", "base-resume")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", _UNSAFE_NAME.sub(" ", text or "")).strip()


def download_name(kind: str, *, full_name: str, company: str, suffix: str) -> str:
    """The name a download is saved under — what an employer sees on an
    uploaded résumé: `<full name> - Resume.pdf` and `<full name> - Cover letter
    (<Company>).txt`, or `Resume.pdf` and `Cover letter.txt` without a name.
    Never the name on disk, which is fixed."""
    name = _clean(full_name)
    if kind == "cover":
        if not name:
            return f"Cover letter{suffix}"
        firm = _clean(company)
        return (f"{name} - Cover letter ({firm}){suffix}" if firm
                else f"{name} - Cover letter{suffix}")
    return f"{name} - Resume{suffix}" if name else f"Resume{suffix}"


def own_resume(career_ops, root, *, owner: bool):
    """(path, media type, download name) of the person's own résumé as a form takes it, or
    None. It is no kit's, so none is needed for it."""
    from pipeline.candidate_profile import ApplyProfile
    path = _upload(Path(root), hosted=owner)
    media = _BASE_TYPES.get(path.suffix.lower()) if path else None
    if media is None or not path.is_file():
        return None
    return path, media, download_name("base-resume", full_name=ApplyProfile.load(Path(career_ops)).full_name,
                                      company="", suffix=path.suffix.lower())


def kit_file(career_ops, root, key: str, kind: str, *, owner: bool):
    """(path, media type, download name) of one file of the kit `key` names, or
    None: an unknown kind, a key that is not a kit key or names no kit, or a
    file that is not there. Every path is derived here — the key picks a
    folder under KITS_DIR and the kind a fixed name in it, or the person's own
    résumé — so nothing a browser sends is a filename. On a hosted board the
    person's résumé must be inside the checkout (`_upload`)."""
    from pipeline.candidate_profile import ApplyProfile
    co = Path(career_ops)
    folder = kit_files.dir_for_key(co, key)
    if folder is None or kind not in KINDS:
        return None
    if kind == "base-resume":
        return own_resume(co, root, owner=owner)
    if kind == "resume":
        path, media, suffix = folder / kit_files.RESUME_PDF, "application/pdf", ".pdf"
    else:
        path, media, suffix = folder / kit_files.COVER_MD, "text/plain; charset=utf-8", ".txt"
    if not path.is_file():
        return None
    company = kit_files.read_kit_json(folder).get("company") or ""
    return path, media, download_name(kind, full_name=ApplyProfile.load(co).full_name,
                                      company=company, suffix=suffix)
