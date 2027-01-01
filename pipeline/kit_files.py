"""Where one posting's apply kit lives: career-ops/output/kits/<key>/, under
fixed names.

Per POSTING, not per company. The tailored résumé and the cover letter used to
be cached as `<Company> - resume.pdf` and `<Company> - cover.md`, so two roles
at one company shared one file: building the second replaced the first (every
earlier pointer to it then named the other role's résumé, and asking for the
first again paid again), and a letter lookup that matched the company by
substring handed "Meta" a letter written for Metabase. The key is the posting
(`screen.posting_key`, the identity Add-Job's duplicate check and the status
locator read a posting by), so every spelling of one posting's link finds one
kit and two postings never share one.

Except where one link is several postings: a careers page several openings of
one employer share. There the role is part of the key too (`kit_key`), because
everything in the folder is one opening's — the description a build tailors
from, the record the page reads, the build the server is running — and keyed by
the link alone, the second opening's build tailored to the first one's saved
description and answered a click with the first one's running build. A job
board's own key (`screen.board_posting_key`, a LinkedIn job id or an Indeed job
key) names exactly one posting, so its kit is the posting's alone, whatever the
row's title says.

The key is 16 hex characters of a sha256, so a path built from it cannot leave
KITS_DIR whatever the link held, and a route can accept one from a browser after
KEY_RE alone. Legacy company-keyed files are never read: they are regenerated
on demand. Imports only the stdlib, screen (for its two posting keys) and
_batch_common's atomic writer.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from pipeline._batch_common import atomic_write_text, create_new
from pipeline.screen import board_posting_key, posting_key

# Under career-ops.
KITS_DIR = Path("output") / "kits"

# The files a kit holds. Fixed names on disk; a download gets a name built for
# the person (apply_kit.download_name), never one of these.
RESUME_PDF = "resume.pdf"
RESUME_MARKER = "resume.pdf.role"     # which role (and preferences) it was built for
COVER_MD = "cover.md"
COVER_MARKER = "cover.md.role"        # which role (and evaluation) it was written for
JD_TXT = "jd.txt"                     # the opening's description, kept
KIT_JSON = "kit.json"                 # what the last build did, said for the page
EMPLOYER_JSON = "employer.json"        # the employer's own posting (pipeline/employer_posting.py)
QUESTIONS_JSON = "questions.json"      # the form's questions, and a draft for each (pipeline/form_answers.py)
CHECKED_JSON = "checked.json"          # what a second AI call said of its drafts, letter and résumé (pipeline/ai_check.py)
SECOND_LOOK_JSON = "second-look.json"  # a second judgement of the role (pipeline/second_look.py)
SECOND_LOOK_MARKER = "second-look.json.role"  # which role (and evaluation) it was compared with

# A kit key as a route accepts it. \A…\Z, not ^…$: `$` also matches before a
# trailing newline.
KEY_RE = re.compile(r"\A[0-9a-f]{16}\Z")


def kit_key(url: str, role: str) -> str:
    """The kit key of the opening `url` and `role` name: the posting, however
    its link is spelled, and — for a link that is no job board's, which several
    openings can share — the role as well, compared without case or extra
    spaces. ValueError for no link at all: every posting-less row would
    otherwise share the key of the empty string."""
    key = posting_key(url)
    if not key:
        raise ValueError("an apply kit needs the posting's link")
    if not board_posting_key(url):
        key = f"{key}\n{' '.join((role or '').split()).casefold()}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def kit_dir(career_ops, url: str, role: str) -> Path:
    """The kit folder for the opening `url` and `role` name (not created here)."""
    return Path(career_ops) / KITS_DIR / kit_key(url, role)


def dir_for_key(career_ops, key) -> Path | None:
    """The kit folder a key a browser sent names, or None unless it is a kit
    key (KEY_RE) and that folder exists."""
    if not isinstance(key, str) or not KEY_RE.match(key):
        return None
    folder = Path(career_ops) / KITS_DIR / key
    return folder if folder.is_dir() else None


def read_marker(path) -> str:
    """A marker's content, stripped; "" when it is missing or unreadable."""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def write_marker(path, text: str) -> None:
    """Write a marker atomically, so a crash never leaves half of one that
    would read as some other role."""
    atomic_write_text(Path(path), text.strip() + "\n")


def replace_marked(marker, replace, text: str) -> None:
    """Put a new file in place with `replace()`, then write its marker: the
    one order both kit writers (the letter, the résumé) use. The OLD marker
    goes first, so nothing — a crash, a failed write, a page read in between
    — ever finds the new file beside a marker that names the old one's role or
    evaluation, which would offer one role's letter or résumé as another's
    current one. A file left without a marker reads as none, and is built
    again. Raises what the unlink, `replace` or the write raise."""
    Path(marker).unlink(missing_ok=True)
    replace()
    write_marker(marker, text)


def save_jd(career_ops, url: str, role: str, text: str) -> bool:
    """Keep the description of the opening `url` and `role` name in its kit, so
    a kit built later tailors from it rather than from the report alone — for an
    Add-Job, which reads one that is cached nowhere else, and for a page a kit
    build fetched. Best effort: False, with a log line, when there is nothing
    to save or it cannot be written; never raises."""
    text = (text or "").strip()
    if not text:
        return False
    try:
        atomic_write_text(kit_dir(career_ops, url, role) / JD_TXT, text + "\n")
        return True
    except (OSError, ValueError) as exc:
        print(f"[kit] could not keep the job description ({type(exc).__name__}: {exc})")
        return False


def add_jd(career_ops, key: str, text: str) -> bool:
    """Keep `text` as the jd.txt of the kit `key` names, only if it has none:
    a description already there — Add-Job's, a build's, or one written meanwhile
    — is never replaced. False when there was one, or nothing to save. For a
    caller that holds a key rather than a link (the daily's artifact);
    ValueError for anything that is not a kit key."""
    if not isinstance(key, str) or not KEY_RE.match(key):
        raise ValueError("not a kit key")
    text = (text or "").strip()
    if not text:
        return False
    path = Path(career_ops) / KITS_DIR / key / JD_TXT
    path.parent.mkdir(parents=True, exist_ok=True)
    return create_new(path, lambda out: out.write((text + "\n").encode("utf-8")))


def read_jd(career_ops, url: str, role: str) -> str:
    """The description save_jd kept for this opening, or ""."""
    try:
        return read_marker(kit_dir(career_ops, url, role) / JD_TXT)
    except ValueError:
        return ""


def read_kit_json(folder) -> dict:
    """What the last build recorded in this kit folder, or {} when it has not
    run or its record cannot be read."""
    try:
        data = json.loads((Path(folder) / KIT_JSON).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_kit_json(folder, data: dict) -> None:
    atomic_write_text(Path(folder) / KIT_JSON, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
