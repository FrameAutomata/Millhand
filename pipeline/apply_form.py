"""Fill in an employer's application form, show the person what it holds, and send it
when they say so, or when Auto does (pipeline/auto_apply.py), if they switched that on.

    python -m pipeline.apply_form 123           the role numbered 123 on the board
    python -m pipeline.apply_form list          what was filled in and sent
    python -m pipeline.apply_form stop | resume the switch that holds everything
    python -m pipeline.apply_form answers       your usual answers, used on every form
    python -m pipeline.apply_form self-id 123   save answers to that form's own
                                                self-identification questions

This decides; pipeline/form_runner.py fills in, and pipeline/applications.py keeps the
record. No AI runs here: answers come from the profile, from the person's usual answers
(pipeline/usual_answers.py), from what they have approved, and from the kit's drafts,
which wait for their yes. Before anything is sent, whoever approved it:

- the employer is not on the never-apply list, which must be there and readable;
- neither the posting nor the site's terms turn automation away;
- every question that must be answered is, by an answer the person gave or approved. What
  only they can say (`form_answers.whose`) they say for this one application, unless it is
  one of their usual answers;
- every line that has them agree to something, on the form or in the posting, was shown
  to them whole and got a yes of its own, unless they said once that a privacy notice may
  be accepted for them, and so did every reason to ask first;
- the form is the one they approved, today's limit isn't reached, and the switch is on.

A form that asks for a login, an identity number or a bot check to be solved is the
person's to fill in. So is one that insists on self-identification, unless they saved
their answers for it; an optional block of it is left blank. When the employer's site
wants a code it has emailed them before it takes the application, **they** read it and
enter it (`enter_code`, or at the terminal) while the form is held open: it is asked for
to know that a person is there, so nothing here may ever read their email for it."""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import html
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from pipeline import (ai_check, applications, apply_kit, apply_mode, countries, cover_letters, employer_posting, form_answers,
                      form_runner, kit_files, never_apply, places, search_config, state_sync, usual_answers, wordings)
from pipeline._batch_common import _employer_tokens, companies_match_ignoring_corporate_form, node_env
from pipeline.applications import (APPLIED, APPROVED, ASK, BY_HAND, CODE, OPEN, READY, SENDING, UNCONFIRMED, Refused, or_ask)
from pipeline.app import data
from pipeline.hosted import load_board_dotenv, owner_mode
from pipeline.role_select import job_for_row
from pipeline.screen import posting_key
from pipeline.stdio import line_buffer_stdout
from pipeline.tracker_layout import career_ops_dir

ROOT = Path(__file__).resolve().parent.parent
RUNNER = (sys.executable, "-m", "pipeline.form_runner")
HELLO_SECONDS = 60           # until it says which version it is, on a machine that is busy
# What is read of one run, in characters. It has shown strangers' pages, and JSON grows
# twentyfold in memory. The picture of a long form is half a million.
LINE_LIMIT, RUN_LIMIT = 8 * 2**20, 24 * 2**20
PER_DAY = 5
ROUNDS = 6                       # a form that asks more as it is filled in is filled in again

# A run that ended for one of these says nothing about the form: it may be tried again.
_TRY_AGAIN = ("bad_job", "browser", "broke", "slow", "not_loaded", "no_go", "upload")
# The form is not the one that was approved, or no longer takes an answer.
_LOOK_AGAIN = ("changed", "unanswered", "gone", "no_option", "two_options")
_NO_SUCH_TOWN = (" It looked for “{}”. If maps write your town another way, or your part of it has a name of its own, "
                 "change it under where you live in 🗂 My answers.")
NOT_KNOWN = ("The form filler can't fill in this role's form: so far it knows Greenhouse's, reached from "
             "a link that is certainly this job's. Use its apply kit.")
TOOK_BACK = applications.TOOK_BACK
RATHER_BY_HAND = "You chose to finish this one by hand."
STOPPED_WAITING = "You stopped applications while it waited for the code from your email, so it wasn't sent."
NOT_ON_A_BOARD = "This board can't fill in application forms yet." + ASK
NO_ANSWER = "The form filler didn't answer"
# The person's own hand kept it from being sent.
THEIR_HAND = (TOOK_BACK, applications.HELD_BACK, RATHER_BY_HAND, STOPPED_WAITING)
_NO_BROWSER = (" It needs Playwright (pip install -r requirements-forms.txt) and a Chromium, "
               "which setup.sh installs, or Chrome.")
_NO_LIST = ("Say which employers you never want to apply to first: add never_apply under filter "
            "in config/search.yml, one name to a line, or never_apply: [] for none.")
_NO_LIST_HOSTED = "This board hasn't been told which employers you never want to apply to, so it fills in no forms." + ASK


# ── the person's rules ───────────────────────────────────────────────────────

@dataclass(frozen=True)
class Rules:
    never: tuple[str, ...]
    per_day: int = PER_DAY
    hidden_check: bool = False   # may a form that checks for bots out of sight be sent?
    places: int | None = None    # how many may wait for the person at once, where the search config says


def _settings(root: Path | None) -> list[Path]:
    root = root or search_config.ROOT
    paths = [root / search_config.SHARED_SEARCH_CONFIG, root / search_config.LOCAL_SEARCH_CONFIG,
             search_config.resolve_search_config(None, root)]
    return [p for p in dict.fromkeys(p.resolve() for p in paths) if p.exists()]


def _cant_be_read(what: str, path: Path) -> Refused:
    return Refused(f"{what} in {path.name} can't be read, so nothing is filled in until it is put right." + or_ask(""))


def settings(root: Path | None = None) -> list[tuple[Path, list[str] | None, dict]]:
    """(the file, its never-apply list if it has one, its `applications` section) for each
    search config in effect. Refused when one can't be read: who is on its list?"""
    import yaml
    out = []
    for path in _settings(root):
        try:
            cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            names, own = (cfg.get("filter") or {}).get(never_apply.KEY), cfg.get("applications") or {}
            own.get("per_day")
        except (OSError, ValueError, AttributeError, yaml.YAMLError):
            raise _cant_be_read("The settings", path) from None
        names = [names] if isinstance(names, str) else names
        if names is not None and (not isinstance(names, list) or any(
                not isinstance(n, str) or not never_apply._words(n) for n in names)):
            raise _cant_be_read("The never-apply list", path)
        out.append((path, names, own))
    return out


def prepares(root: Path | None = None) -> bool:
    """Is the daily run (pipeline/packets.py) to fill in forms? Only where a search config
    says `applications: prepare: true`, or Auto is on, and no config says otherwise."""
    said = [own["prepare"] for _, _, own in settings(root) if "prepare" in own]
    return all(answer is True for answer in said) and (bool(said) or applications.auto()["on"])


def read_rules(root: Path | None = None) -> Rules:
    """The never-apply list and the `applications` settings, from every search config in
    effect, the more cautious where two differ. The employers the person added on the board
    (`applications.auto`) are on the list too, whether or not Auto is on. Refused when one
    can't be read or has no never-apply list to go by: nothing is sent on a guess that there
    is none. With no `per_day` in either, more than the standard may go in a day if the
    person asked for more in Auto's settings, and how many wait for them is packets' to say."""
    never, days, hidden, own_auto = None, [], [], applications.auto()
    for path, names, own in settings(root):
        limit, check = own.get("per_day"), own.get("hidden_check")
        if names is not None:
            never = (never or []) + names
        if limit is not None:
            if type(limit) is not int or limit < 0:
                raise _cant_be_read("applications: per_day", path)
            days.append(limit)
        if check is not None:
            if check not in ("send", "stop"):
                raise _cant_be_read("applications: hidden_check (send or stop)", path)
            hidden.append(check == "send")
    if never is None:
        raise Refused(_NO_LIST_HOSTED if owner_mode() else _NO_LIST)
    never, most = [*never, *own_auto["never"]], min(days, default=None)
    return Rules(tuple(dict.fromkeys(never)), max(PER_DAY, own_auto["per_day"]) if most is None else most, bool(hidden) and all(hidden), most)


def leaves_to_them(root: Path | None = None) -> list[str]:
    """What the settings switch off, for whoever set a board up and wonders."""
    return [*([] if read_rules(root).hidden_check else
              ["forms that check for bots out of sight, most of them, are left to the person (applications: hidden_check)"]),
            *([] if prepares(root) else ["the daily run fills in none (applications: prepare)"])]


def _role(rules: Rules, row: dict):
    """The row as a job, or Refused when nothing may be prepared for it."""
    company = row.get("company") or ""
    if never_apply.matches(company, rules.never):
        raise Refused(never_apply.REFUSAL.format(company=company))
    if row.get("status_canonical") != "Evaluated":
        raise Refused(f"The board shows this role as {row.get('status') or 'having no status'}, so it isn't applied to.")
    job = job_for_row(row)
    if job is None:
        raise Refused("This role has no link to a posting.")
    return job


# ── what the posting and the form say ────────────────────────────────────────

# "You waive any right to a jury trial", "gives Globex permission to run a background check".
_ON = r"(?:[^.!?\n]|\.(?=\W))"                   # past the dot of "Globex, Inc. permission", and not into "rigor.We"
_GIVES = (r"(?:opt(?:ing)?[- ]?in|waiv(?:e|es|ing)|declar(?:e|es|ing)|represents?(?: and warrants?)? that|(?:be |is |are )?bound by|"
          rf"(?:give|gives|giving|grants?|granting)\b{_ON}{{0,80}}\b(?:permission|right|licen[cs]e))\b")
_BY_APPLYING = re.compile(
    r"\bby (?:clicking|selecting|checking|agreeing|submitting|applying|typing|signing|completing|sending|providing|entering|continuing|"
    rf"proceeding)\b{_ON}{{0,200}}\b(?:you|i|we|candidates?|applicants?)\b{_ON}{{0,60}}"
    r"\b(?:(?:allow|permit|release)s?\b|(?:agree|acknowledge|consent|certif|confirm|understand|accept|authori[sz]e|attest|warrant)\w*|"
    rf"{_GIVES})", re.I)
# "Submission of an application means that you consent to ...", "Applicants agree to ...".
_SENDING_MEANS = re.compile(
    r"(?=.*\b(?:submi(?:t|ts|tted|tting|ssion)|apply|applying|applicants?|candidates?|(?:your|this|the|an|my|any|each|job|employment|of) applications?)\b)"
    r"(?=.*\b(?:agree|agrees|agreeing|agreement to|consent|consents|consenting|acknowledge|acknowledges|acknowledging|certif(?:y|ies|ying)|"
    r"attest|attests|authori[sz]e|authori[sz]es|acceptance of|accepts? (?:our|the|these|this|its|all))\b"
    rf"|.*\b{_GIVES})", re.I)
_SENTENCE = re.compile(r"(?<!\bInc\.)(?<!\bLtd\.)(?<!\bCorp\.)(?<!\bCo\.)(?<!\bNo\.)(?<!\be\.g\.)(?<!\bi\.e\.)(?<=[.!?])\s+(?=\W?[A-Z])|\n+")


# The list on the U.S. government's own disability form, which many employers use as it is.
_DISABILITIES = "Disabilities include, but are not limited to:"


def _agrees(line: str) -> bool:
    """Does this line have them agree to something? One too long to be read whole is
    theirs to read."""
    most = form_answers.TOO_LONG
    if len(line) > most and not line.startswith(_DISABILITIES):
        return True
    return any(form_answers.whose("", line[at:at + most]) == form_answers.CONSENT for at in range(0, len(line), most // 2))


def statements(words: list[str], questions: list[dict]) -> list[str]:
    """What a person agrees to by sending the form, and no question asks: the lines
    beside its button, and what the posting says that applying means."""
    form, *posting = [*words, ""]
    asked = {text for q in questions for text in (q["label"], q["hint"], *(q["options"] or [])) if text}
    for text in sorted(asked, key=len, reverse=True):
        form = re.sub(rf"(?<!\w){re.escape(text)}(?!\w)\s*\*?", "\n", form)
    said = [s for s in _SENTENCE.split(form) if _agrees(s) or _BY_APPLYING.search(s) or _SENDING_MEANS.match(s)]
    said += [s for s in _SENTENCE.split("\n".join(posting)) if _BY_APPLYING.search(s) or _SENDING_MEANS.match(s)]
    return list(dict.fromkeys(s.strip() for s in said))


def _same_employer(a: str, b: str) -> bool:
    a, b = html.unescape(a), html.unescape(b)
    key = "".join(_employer_tokens(a))
    return bool(key) and key == "".join(_employer_tokens(b)) or companies_match_ignoring_corporate_form(a, b)


def same_opening(a: dict, b: dict) -> bool:
    """Do two applications look like one: this title, at this employer?"""
    return employer_posting.same_title(a["role"], b["role"]) and _same_employer(a["company"], b["company"])


def same_job(a: dict, b: dict) -> bool:
    """`same_opening` for applications, or one and a row, by the board's names and the
    form's: "Globex Labs" there may be "Globex" here."""
    def known_as(app):
        about = app.get("about") or {}
        return [{"company": c, "role": r} for c in {app["company"], about.get("company") or app["company"]}
                for r in {app["role"], about.get("title") or app["role"]}]
    return any(same_opening(x, y) for x in known_as(a) for y in known_as(b))


def on_never_list(app: dict, names) -> bool:
    """Is the form a never-apply employer's, whatever the board calls it?"""
    return never_apply.matches((app.get("about") or {}).get("company"), names)


def applied_to(co: Path, rows: list[dict]) -> list:
    """The roles the board shows as applied to."""
    from pipeline import handoff
    return handoff._sent_on_the_board(co, rows)


def among(applied: list, job, app: dict, *, alike: bool = False) -> bool:
    """Is this job, or this title at this employer, one of those `applied_to`? One applied
    to by hand, from another job board's row, is on record nowhere else. `alike` is for
    asking them: a "Senior" one may be the same job, and may not."""
    from pipeline import handoff
    return any(role.key == handoff.role_key(job.company, job.role)
               or alike and _same_employer(role.company, job.company) and employer_posting.same_title(role.role, job.role)
               or app["id"] in (id_in(role.url, role.company), id_in(role.employer_url, role.company))
               for role in applied)


def _checks(co: Path, rules: Rules, job, jd: str, app: dict) -> tuple[str, list[dict]]:
    """(why this is not for the form filler, or "", everything that needs a yes of its
    own). Refused when the form itself turns out to be a never-apply employer's."""
    about, posting = app["about"], " ".join(app["words"][1:])
    if on_never_list(app, rules.never):
        raise Refused(never_apply.REFUSAL.format(company=about["company"]))
    system = apply_mode.system_of(app["url"])
    if system and system.quote:
        return f"{system.name}'s terms turn automation away: “{system.quote}”", []
    asked = "\n".join(f"{q['label']}\n{q['hint']}" for q in _in_order(app))
    if said := apply_mode.bars_agents(jd) or apply_mode.bars_agents("\n".join(app["words"])) or (
            app.get("with_ai") and apply_mode.bars_agents(asked)):
        return f"The posting says: “{said}”", []
    if app.get("with_ai") and (said := ai_check.NO_AI.search(apply_mode._plain("\n".join([jd, *app["words"], asked])))):
        return f"The posting doesn't seem to want what an AI wrote: “{said[0]}”", []
    if app["check"] != "off" and not rules.hidden_check:
        return form_runner.WHY["hidden_check"], []
    first = [apply_mode.ask_first(job.company, job.role, jd, rules.never),
             apply_mode.ask_first(about["company"], about["title"], posting, rules.never)]
    if not _same_employer(job.company, about["company"]):
        first.append(f"The board says {job.company}, and the form is {about['company'] or 'nobody'}'s.")
    if not employer_posting.same_title(job.role, about["title"]):
        first.append(f"The board says {job.role}, and the form is for {about['title'] or 'no title'}.")
    home = countries.searched(search_config.load_search_config(root=search_config.ROOT))
    if away := job.area or countries.elsewhere(about.get("place") or "", home) * (not countries.open_to(countries.offers("\n".join(app["words"])), home)):
        first.append(f"It is outside the places you search: {away}.")
    if app.get("tries"):
        first.append(f"This was sent before ({app['tries'][-1][:10]}), and the employer's site turned it away, as it "
                     "wanted the code from your email. Go on only if no confirmation has come from them, and you haven't "
                     "applied by hand since.")
    for other in applications.everything():
        if (other["id"] != app["id"] and (at := applications.sent_at(other["id"]))
                and same_job(other, {**app, "company": job.company, "role": job.role})):
            first.append(f"An application for this title there was sent, or may have been ({at[:10]}).")
            break
    else:
        if among(applied_to(co, _rows(co)), job, app, alike=True):
            first.append("Your board shows that you already applied for this job, or for one with this title there.")
    return "", [*({"text": t, "why": "first"} for t in dict.fromkeys(filter(None, first))),
                *({"text": t, "why": "agree"} for t in statements(app["words"], app["form"]))]


# ── an answer for each question ──────────────────────────────────────────────

FILLED, BLANK, DRAFT, NEEDED, STOPS = "filled", "blank", "draft", "needed", "stops"
SHORT = 6       # words: more is a text and not a fact, so it may be about the employer it was written for


# "Upload your most recent CV", and neither "A writing sample, separate from your resume" nor "Resume and transcript".
_THE_RESUME = re.compile(r"(?!.*\b(?:not|separate\w*|besides|other than|in addition|samples?|portfolios?|references?|referees?|transcripts?|"
                         r"publications?|certificat\w*|letters?|supplement\w*|additional|documents)\b).*(?:\b(?:resume|cv|curriculum vitae)\b|résumé)",
                         re.I | re.S)


def _in_order(app: dict) -> list[dict]:
    """The form's questions, each that appeared as others were answered after the one
    it is named for (`question_1-freeform`), where there is one."""
    out = list(app["form"])
    for q in app["extra"]:
        at = max((i for i, was in enumerate(out) if q["key"].startswith(was["key"])), default=len(out) - 1)
        out.insert(at + 1, q)
    return out


def _city(career_ops) -> dict | None:
    """What to type in a form's search for a city, and which of its choices will do. The
    region in full: a form hides every town it found whose name hasn't what was typed in
    it, and it writes "Springfield, Missouri, United States"."""
    from pipeline import handoff
    where = handoff._dsect(handoff._load_yaml_or_empty(Path(career_ops) / "config" / "profile.yml"), "location")
    where = usual_answers.read(career_ops).facts.get("home") or where
    city, state, country = (str(where.get(k) or "").strip() for k in ("city", "state", "country"))
    if not (city and state and country):
        return None
    states, countries = places.spellings(state, country)
    city = places.town_name(city, state, country)
    return {"find": f"{city}, {max(sorted(states), key=len)}", "accept": sorted(f"{city}, {s}, {c}" for s in states for c in countries)}


def _self_id() -> tuple[list[dict], dict]:
    """(their answers to the exact questions of forms, what they said once for every form)"""
    kept = applications._read(applications.DIR / applications.SELF_ID) or {}
    exact, once = kept.get("answers"), kept.get("usual")
    return ([a for a in exact if isinstance(a, dict)] if isinstance(exact, list) else [],
            {k: v for k, v in once.items() if isinstance(v, str)} if isinstance(once, dict) else {})


def _exact(answers: list[dict], item: dict) -> dict | None:
    return next((a for a in answers if form_answers._asks({"question": a.get("question") or "", "after": a.get("after") or ""}, item)), None)


def about_you() -> list[dict]:
    """What the page asks the person about themselves, with what they saved."""
    _, once = _self_id()
    return [{"name": name, "ask": ask, "choices": [list(c) for c in choices], "value": once.get(name, "")}
            for name, (ask, choices) in wordings.SELF_ID_FIELDS.items()]


def save_about_you(said: dict[str, str]) -> None:
    """Keep what the person says of themselves, for every form that asks it. A changed
    answer takes the place of the ones they gave to a form's own question about it."""
    fields = wordings.SELF_ID_FIELDS
    if any(name not in fields or value and value not in dict(fields[name][1]) for name, value in said.items()):
        raise Refused("Choose one of the answers there.")
    with applications.changing:
        exact, once = _self_id()
        changed = {name for name, value in said.items() if once.get(name) and once[name] != value}
        changed |= {"race"} if "hispanic" in changed else set()          # "Ethnicity" may have been either
        exact = [a for a in exact if wordings.self_id({"label": str(a.get("question") or ""), "hint": "", "options": ["", ""]}, {})[0] not in changed]
        now = {name: value for name, value in {**once, **said}.items() if value}
        applications._write(applications.DIR / applications.SELF_ID, {"answers": exact, "usual": now})
        if now != once:
            applications.hold_approved(applications.ANSWERS_CHANGED)


def _fits(answer: str, item: dict) -> str:
    """`answer` as this question takes it, or ""."""
    return form_answers._chosen(answer, item) if item["options"] else answer.strip()


def sort_out(career_ops, job, app: dict) -> list[dict]:
    """The form's questions in order, each with its answer and a `state`: filled, blank
    (left alone), draft (the kit's, for them to approve), needed (theirs to answer) or
    stops (nothing the form filler may put there). One got ready to go by itself has no
    drafts, or is filled in with the ones that may go unread (`for_auto`). `unread` is
    whether what goes there, a file included, is an AI's that nobody has read."""
    questions, about = _in_order(app), app.get("about") or {}
    items = form_answers.on_form(career_ops, job, [
        {**q, "id": q["key"], "label": q["label"] or " / ".join(q["options"] or []), "options": q["options"] or [],
         "kind": "file" if q["kind"] == "file" else "text" if not q["options"] else "choices" if q["many"] else "choice"}
        for q in questions], {k: about[k] for k in ("company", "place") if about.get(k)}, profile=apply_kit._profile_text())
    exact, once = _self_id()
    for q, item in zip(questions, items):
        item.update(max=q["max"], lookup=q["lookup"], self_id=item["note"] == form_answers.SELF_ID)
        given = app["given"].get(item["id"]) or {}
        given = given if given.get("label") == item["label"] else {}
        status, answer = item["status"], item["answer"] or ""
        if app.get("auto") and item.get("elsewhere") and not item["options"] and len(answer.split()) > SHORT:
            status, item["note"] = "", ""        # written on another employer's form, and nobody looks at this one
        drafted = DRAFT if not app.get("auto") or app.get("with_ai") and q["required"] else ""
        state = {"approved": FILLED, "profile": FILLED, "usual": FILLED,
                 "draft": FILLED if app.get("with_ai") and item["sure"] else drafted}.get(status)
        state = state or (NEEDED if q["required"] else BLANK)
        if q["kind"] in ("secret", "unknown"):
            state = STOPS
        elif q["kind"] == "file":
            which = "cover" if re.search(r"cover", f"{q['key']} {q['label']}", re.I) else (
                "resume" if q["key"] == "resume" or _THE_RESUME.match(q["label"]) else "")
            answer = which if which in app["files"] else ""
            state = FILLED if answer else STOPS if q["required"] else BLANK
        elif q["lookup"]:
            item["city"] = _city(career_ops) if status in ("profile", "usual") else None
            state = FILLED if item["city"] else STOPS if q["required"] else BLANK
        elif item["note"] == form_answers.IDENTITY:
            state = STOPS
        elif item["self_id"]:
            mine = _exact(exact, item)           # "" when they want this one left blank
            answer = mine and _fits(str(mine.get("answer") or ""), item)
            if not answer and not (mine and not mine.get("answer")) and not item["after"]:
                answer = wordings.self_id(item, once)[1]
            state = FILLED if answer else STOPS if q["required"] else BLANK
        elif given:
            answer, item["source"] = given["answer"], ""
            state = (FILLED if _fits(answer, item) else NEEDED) if answer else BLANK if not q["required"] else NEEDED
        if state == FILLED and item["max"] and len(answer) > item["max"]:
            state, item["note"] = NEEDED, f"The form takes {item['max']} characters, and this has {len(answer)}."
        item.update(state=state, answer=answer if state in (FILLED, DRAFT) else "",
                    unread=state == FILLED and (app["files"][answer].get("ai", True) if q["kind"] == "file" else
                                                status == "draft" and answer == item["answer"] and not given))
        if state in (FILLED, STOPS) or given:
            item["near"] = None
    return items


def _for_runner(item: dict) -> dict:
    if item["kind"] == "file":
        return {"file": item["answer"]}
    if item["lookup"]:
        return item["city"]
    return {"pick": item["answer"].split("\n")} if item["options"] else {"text": item["answer"]}


def _filled(items: list[dict]) -> tuple[dict, list[str], list[str]]:
    """What the form filler is given: (each answer by its question, the questions left blank),
    and which of the answers are an AI's that nobody has read."""
    return ({i["id"]: _for_runner(i) for i in items if i["state"] == FILLED}, [i["id"] for i in items if i["state"] == BLANK],
            [i["id"] for i in items if i["unread"]])


def fits(app: dict, items: list[dict]) -> bool:
    """Do today's answers come to what the form was filled in with?"""
    return _filled(items)[:2] == (app["answers"], app["blank"])


def answer(career_ops, job, app: dict, item: dict, said: str) -> None:
    """Take the person's own answer to one question: kept for other forms when it is of
    use to them, else for this application alone. A blank one leaves the question alone."""
    said = said.strip()
    if item["self_id"] or item["state"] == STOPS or item["kind"] == "file" or item["lookup"]:
        raise Refused("That one can't be changed here.")
    if said and not (said := _fits(said, item)):
        raise Refused("Choose one of the form's own answers.")
    if not said and item["required"]:
        raise Refused("The form insists on an answer to that one.")
    if item["max"] and len(said) > item["max"]:
        raise Refused(f"The form takes {item['max']} characters, and that has {len(said)}.")
    applications.refuse_if_sent(app["id"])
    app["touched"] = True                        # `applications.out_of_reach`
    app["given"].pop(item["id"], None)
    if said and item["status"] not in (form_answers.YOURS, form_answers.PROFILE, form_answers.USUAL):
        about = {k: app["about"].get(k) or "" for k in ("company", "place")}
        try:
            form_answers.save(job, item, said, wordings.country_of({**about, "asks_about": wordings.asks_about(_in_order(app))}))
        except form_answers.NotSaved as exc:
            raise Refused(str(exc)) from None
    else:
        app["given"][item["id"]] = {"label": item["label"], "answer": said}
    applications.reopen(app)


def agree(app: dict, text: str) -> None:
    """Take the person's yes to one of the lines they were shown whole."""
    if text not in [a["text"] for a in app["asks"]]:
        raise Refused("The application has changed since you looked at it. Look at it again first.")
    if text not in app["agreed"]:
        app.update(agreed=[*app["agreed"], text], touched=True)
        applications.reopen(app)


def keep_self_id(app: dict, items: list[dict], said: dict[str, str]) -> int:
    """Save the person's own answers (by question id) to this form's self-identification
    questions, for every form that asks the same; an empty one forgets it, or has this
    question left blank where their usual answer would fill it in. How many are kept now."""
    kept, once = _self_id()
    for item in items:
        if not item["self_id"] or item["id"] not in said:
            continue
        given = said[item["id"]].strip()
        if given and not (given := _fits(given, item)):
            raise Refused("Choose one of the form's own answers.")
        if not given and not item["answer"]:     # one they have may not fit this form: they weren't shown it
            continue
        was = _exact(kept, item)
        kept = [a for a in kept if a is not was]
        if given != wordings.self_id(item, once)[1]:
            kept.append({"question": item["label"], "after": item["after"], "answer": given})
    applications._write(applications.DIR / applications.SELF_ID, {"answers": kept, "usual": once})
    app["touched"] = True
    if not applications.sent_at(app["id"]):
        if app["state"] == BY_HAND and app.get("only_self_id"):
            applications.save(app, OPEN)         # which was all that stood in the way
        else:
            applications.reopen(app)
    return sum(bool(a.get("answer")) for a in kept)


def unanswered(app: dict, items: list[dict]) -> int:
    """How many things are still theirs to answer, approve or agree to."""
    return sum(i["state"] in (NEEDED, DRAFT) for i in items) + sum(a["text"] not in app["agreed"] for a in app["asks"])


# ── the form filler ──────────────────────────────────────────────────────────

def _errors():
    """Where this process's own errors go now: the daily run keeps them in its log."""
    try:
        sys.stderr.fileno()
        return sys.stderr
    except (AttributeError, OSError, ValueError):
        return None


class _Child:
    """The form filler as a process of our own."""

    def __init__(self):
        self.process = subprocess.Popen(RUNNER, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
                                        cwd=ROOT, env=node_env(), start_new_session=True, stderr=_errors())
        self.tell, self.says = self.process.stdin, self.process.stdout

    def hush(self) -> None:
        self.tell.close()

    def give_up(self) -> None:
        self.process.terminate()                 # it ends its browser first

    def end(self) -> None:
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


class _Service:
    """The form filler as a service, one connection to each run. It has none of our keys
    and can't reach what we can."""

    def __init__(self, at: str):
        if not hasattr(socket, "AF_UNIX"):       # Windows
            raise _no_answer()
        self.socket = socket.socket(socket.AF_UNIX)
        try:
            self.socket.settimeout(HELLO_SECONDS)        # a full queue would keep it waiting for good
            self.socket.connect(at)
            self.socket.settimeout(None)
        except OSError:
            self.socket.close()
            raise _no_answer() from None
        self.tell, self.says = (self.socket.makefile(how, encoding="utf-8") for how in "wr")

    def hush(self) -> None:
        self.tell.flush()
        self.socket.shutdown(socket.SHUT_WR)

    def give_up(self) -> None:
        with contextlib.suppress(OSError):
            self.socket.shutdown(socket.SHUT_RDWR)       # closing it would not wake a read that is waiting

    def end(self) -> None:
        for each in (self.tell, self.says, self.socket):
            with contextlib.suppress(OSError):
                each.close()


def _no_answer() -> Refused:
    return Refused(f"{NO_ANSWER}, so nothing was filled in or sent. Try again in a few minutes."
                   + (" If it goes on, ask whoever runs this server." if owner_mode() else ""))


@contextlib.contextmanager
def _within(seconds: float, filler):
    """Give up on it after `seconds`, or after as many as `start` is told since."""
    clock = None

    def start(seconds: float) -> None:
        nonlocal clock
        if clock:
            clock.cancel()
        clock = threading.Timer(seconds, filler.give_up)
        clock.start()
    start(seconds)
    try:
        yield start
    finally:
        clock.cancel()


def _heard(says):
    """The events it tells, to the very end and not only to `done`: a service has no room
    for the next run until this one is gone."""
    left = RUN_LIMIT
    while left > 0 and (line := says.readline(LINE_LIMIT)):
        left -= len(line)
        event = json.loads(line)
        if event.get("event") in ("hello", "form", "held", "ready", "code", "done"):
            yield event


def greet(filler) -> None:
    """Hear which version it is before it is told anything."""
    said = {}
    with _within(HELLO_SECONDS, filler), contextlib.suppress(*_ODD):
        said = next(_heard(filler.says), {})
    if said.get("event") != "hello":
        raise _no_answer()
    if said.get("protocol") != form_runner.PROTOCOL:
        raise Refused(f"{NO_ANSWER} as this board expects: one of the two needs an update. Nothing was filled in or sent." + or_ask(""))


# It died, or said something odd: `done` is missing, and that is what counts.
_ODD = (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError)


def filler():
    """The form filler, started or connected to. Refused where a board has none: its own
    process holds its keys and reaches the home network, which no browser of ours may."""
    if at := os.environ.get(form_runner.SOCKET_ENV, "").strip():
        return _Service(at)
    if owner_mode():
        raise Refused(NOT_ON_A_BOARD)
    return _Child()


def _run(app: dict, mode: str, *, ready=None, code=None, **job) -> dict:
    """One run of the form filler. Its events by name, with `done` always there.
    `ready` is called once the form is filled in to be sent, and what it raises stops
    that: only its return says go. `code` is called each time the employer's site has
    refused it until it is told the code it emailed the person, and returns that code, or
    "" for none; without it, being asked for one is the end."""
    answers = {key: {"file": _attached(app, a["file"])} if "file" in a else a for key, a in (job.pop("answers", None) or {}).items()}
    applications.still_here()
    if code:
        job["code"] = "ask"
    runner = filler()
    # `told`: it may have sent the application since it last said that it hadn't.
    events, told, problem, awaited = {}, False, None, "ready"
    try:
        greet(runner)
        with _within(form_runner.MAX_SECONDS + 60, runner) as again, contextlib.suppress(*_ODD):
            with contextlib.suppress(OSError):   # refused before the end of it, and why is still to be read
                runner.tell.write(json.dumps({"mode": mode, "url": app["url"], "answers": answers, **job}) + "\n")
                runner.tell.flush()
            for event in _heard(runner.says):
                name = event.pop("event")
                events[name] = event
                if name != awaited:
                    continue
                told = False
                try:
                    if name == "ready":
                        ready(event)
                        say = "go"
                    else:
                        again(form_runner.MAX_SECONDS + form_runner.CODE_SECONDS + 60)
                        say = code(event)
                except Exception as exc:         # noqa: BLE001 - raised again below, once the browser is gone
                    problem, say = exc, ""
                awaited = "code" if say and code else ""
                with contextlib.suppress(OSError):       # it had given up, and says so
                    if say:
                        runner.tell.write(say + "\n")
                        runner.tell.flush()
                        told = True              # what nobody was there to take sends nothing
                    if not awaited:
                        runner.hush()
    finally:
        if "done" not in events:
            runner.give_up()
        runner.end()
    if problem:
        raise problem
    events.setdefault("done", {"outcome": form_runner.UNCONFIRMED if told else form_runner.NOT_SENT, "why": "broke"})
    return events


def _attached(app: dict, which: str) -> dict:
    """A file as it was approved."""
    kept = app["files"][which]
    data_ = (applications.folder(app["id"]) / kept["path"]).read_bytes()
    if hashlib.sha256(data_).hexdigest() != kept["sha"]:
        raise Refused(f"{kept['name']} has changed since it was put in this application.")
    return {"name": kept["name"], "type": kept["type"], "data": base64.b64encode(data_).decode()}


def _why(done: dict) -> str:
    labels = [str(q.get("label") or " / ".join(q.get("options") or []) or q.get("key") or "") for q in done.get("detail") or []]
    named = "; ".join(filter(None, labels))
    return form_runner.WHY.get(done.get("why"), form_runner.WHY["broke"]) + (f" ({named[:300]})" if named else "")


def _stopped(app: dict, done: dict) -> dict:
    """Keep why a run ended before anything was sent."""
    app["by_rule"] = False
    if done["why"] in _TRY_AGAIN or done["why"] not in form_runner.WHY:      # a newer one's reason isn't the form's fault
        raise Refused(_why(done) + (or_ask(_NO_BROWSER) if done["why"] == "browser" else " Nothing was sent. Try again."))
    return applications.save(app, BY_HAND, _why(done))


def _picture(app: dict, name: str, event: dict) -> None:
    if event.get("picture"):
        (applications.folder(app["id"]) / name).write_bytes(base64.b64decode(event["picture"]))


# ── start, fill in, send ─────────────────────────────────────────────────────

def _links(career_ops, job) -> list[str]:
    """Where this role's form may be: the employer's own posting where it is certainly the
    same job, and the link the role was found at."""
    posting = employer_posting.saved(career_ops, job)
    return [posting.url if posting and posting.status == employer_posting.CONFIRMED else "", job.url]


def address(career_ops, job) -> str:
    """The form of this role, on a hiring system the form filler knows. The system itself
    is asked about a link on the employer's own site."""
    links = _links(career_ops, job)
    known = next((link for link in links if applications.id_of(link)), "") or form_answers.form_address(links, job.company)
    return known.split("?")[0].split("#")[0].rstrip("/")


def id_in(url: str, company: str) -> str:
    """The name of the application for the job a link is about, one on the employer's own
    site (`?gh_jid=`) included, or "". Read from the link, with nobody asked."""
    return applications.id_of(url) or next(
        (f"greenhouse-{job_id}" for *_, job_id in form_answers._greenhouse(url or "", company)), "")


def form_of(career_ops, job) -> str:
    """The name this role's application has, or would have, or "" for a form nobody knows."""
    return next(filter(None, (id_in(link, job.company) for link in _links(career_ops, job))), "")


def _kit_files(career_ops, row: dict, job, *, owner: bool):
    """(which, what the kit says of it, its media type, its name, its content) for the
    kit's résumé and letter as they are now."""
    kit = apply_kit.kit_state(career_ops, ROOT, row, hosted=owner)
    for which in ("resume", "cover"):
        kind = (kit[which]["url"] or "").rsplit("/", 1)[-1]
        found = apply_kit.kit_file(career_ops, ROOT, kit_files.kit_key(job.url, job.role), kind, owner=owner) if kind else None
        if found is not None:
            path, media, name = found
            yield which, kit[which], media, name, path.read_bytes()


OWN_GOES = "Your own résumé goes. The check held back the one made for this role: {why}"


def _files(career_ops, row: dict, job, app: dict, *, owner: bool):
    """What goes in this application now, as `_kit_files` gives it: the kit's files. In one
    that may go by itself it is the person's own résumé alone, or, `with_ai`, each of the
    kit's that is current and says nothing their profile doesn't (`apply_kit.unsound`)."""
    if not app.get("auto"):
        return [(which, {**kit, "note": kit["note"] or ai_check.finding(apply_kit.unsound(career_ops, job, which, rest[-1]))}, *rest)
                for which, kit, *rest in _kit_files(career_ops, row, job, owner=owner)]
    own = apply_kit.own_resume(career_ops, ROOT, owner=owner)
    files = {"resume": ("resume", {"state": "untailored", "note": "", "label": "Your résumé (not tailored)"},
                        own[1], own[2], own[0].read_bytes())} if own else {}
    for which, kit, *rest in _kit_files(career_ops, row, job, owner=owner) if app.get("with_ai") else ():
        if kit["state"] not in ("tailored", "ready"):
            continue
        if not (fault := apply_kit.unsound(career_ops, job, which, rest[-1])):
            files[which] = (which, {**kit, "note": ""}, *rest)
        elif which in files:
            files[which][1]["note"] = OWN_GOES.format(why=fault)
    return list(files.values())


def outdated(career_ops, row: dict, job, app: dict, *, only_files: bool = False) -> bool:
    """Has the résumé or the letter been made again since they were put in this
    application, or (unless `only_files`) the profile they were made from changed?"""
    now = list(_files(career_ops, row, job, app, owner=owner_mode()))
    return (not only_files and any(kit["state"] == "stale" for _, kit, *_ in now)
            or {which: hashlib.sha256(content).hexdigest() for which, *_, content in now}
            != {which: kept["sha"] for which, kept in app["files"].items()})


def _copy_files(career_ops, row: dict, job, app: dict, *, owner: bool) -> None:
    """Put its files in the application, as they are now. `ai` is whether one was written
    by an AI, which is so of all but the person's own résumé."""
    app["files"] = {}
    for which, kit, media, name, content in _files(career_ops, row, job, app, owner=owner):
        sha = hashlib.sha256(content).hexdigest()    # in its name: the record on the disk may still mean the last one
        at = applications.folder(app["id"]) / f"{which}-{sha[:12]}{Path(name).suffix}"
        at.write_bytes(content)
        app["files"][which] = {"name": name, "type": media.split(";")[0], "path": at.name, "sha": sha, "note": kit["note"] or "",
                               "label": kit.get("label") or "Cover letter", "ai": which == "cover" or kit["state"] != "untailored"}
    app["kit"] = True


def _take(app: dict, form: dict) -> None:
    """Keep a form as it was just read. What was agreed to for them is looked at afresh."""
    once = {a["text"] for a in app.get("asks") or [] if a.get("usual")}
    app["agreed"] = [text for text in app["agreed"] if text not in once]
    app.update(form=form["questions"], extra=[], added=[], asks=[], seen=form["seen"], check=form["check"], words=form["words"],
               about={k: form.get(k) or "" for k in ("company", "title", "place")})


_reading = threading.local()


@contextlib.contextmanager
def one_reading(rows: dict | None = None):
    """The board is read once for all that this thread asks in here, which takes a moment each
    time, or not at all where `rows` has it. For looking many applications over, never for the
    last word on one."""
    _reading.rows = dict(rows or {})
    try:
        yield
    finally:
        del _reading.rows


def _rows(co: Path) -> list[dict]:
    kept = getattr(_reading, "rows", {})
    if co not in kept:
        kept[co] = state_sync.board_rows(co / "data" / "applications.md")
    return kept[co]


def is_for(app: dict, row: dict) -> bool:
    """Is this the row on the board the application was started from?"""
    return ((row["company"], row["role"]) == (app["company"], app["role"])
            and posting_key(data.extract_url(row["notes"])) == posting_key(app["found"]))


def _on_board(rows: list[dict], app: dict) -> dict:
    """This application's row as the board shows it now. Its number may have changed."""
    mine = [r for r in rows if is_for(app, r)]
    if len(mine) != 1:
        raise Refused(f"The board has {len(mine) or 'no'} roles for this posting, so it isn't clear which one this is.")
    return mine[0]


def started_elsewhere(rows: list[dict], app: dict, row: dict) -> dict | None:
    """The other row of the same job, found on another job board, that this application
    belongs to and that is still open, if there is one."""
    others = [r for r in rows if is_for(app, r) and r.get("status_canonical") == "Evaluated" and not applications.out_of_reach(app, r)]
    return others[0] if len(others) == 1 and not is_for(app, row) and app["state"] != BY_HAND else None


def read_form(career_ops, row: dict, *, owner: bool = False, wait: float = 0, again: bool = False, theirs: bool = False) -> dict:
    """Open this role's application and read its form, with no AI and nothing filled in.
    The record comes back `open`, or `by hand` when the form or its page rules it out, and
    it isn't Auto's to send unless the daily run says so again (`for_auto`).
    `owner` is a hosted board's: a link of theirs is not followed onto its network.
    `again` is the person asking for one that `applications.wanted_a_code` once more, and
    `theirs` whether it is the person who starts it, which Auto then leaves to them."""
    applications.refuse_if_stopped()
    rules, co = read_rules(), Path(career_ops)
    job = _role(rules, row)
    url = address(co, job)
    if not url:
        apply_kit._look_up_employer(co, job, public_only=owner, fetch=True)
        url = address(co, job)
    app_id = applications.id_of(url)
    if not app_id:
        raise Refused(NOT_KNOWN)
    with applications.one_at_a_time(wait):
        applications.refuse_if_stopped()
        rules = read_rules()                     # both may have changed while this waited
        job = _role(rules, row)
        app = applications.load(app_id) or applications.new(app_id)
        if not (again and applications.wanted_a_code(app)):
            applications.refuse_if_sent(app["id"])
        if app.get("rev") and (other := started_elsewhere(_rows(co), app, row)):
            raise Refused(f"This is the same job as role {other['num']} on your board, and its application is there.")
        app.update(url=url, num=job.num, company=job.company, role=job.role, found=job.url, answers={}, blank=[],
                   approved="", listed=bool(app["kit"] or app.get("listed")), kit=False, only_self_id=False, auto="", with_ai="", parked=False,
                   theirs=theirs or bool(app.get("theirs")))
        events = _run(app, "read")
        if app.get("sent_at"):
            applications.let_go(app)
        if "form" not in events or events["done"]["outcome"] != form_runner.READ:
            return _stopped(app, events["done"])
        _take(app, events["form"])
        try:
            return _judged(app, _look(co, rules, job, app)[0])
        except Refused as exc:
            if on_never_list(app, rules.never):  # under another name: kept, so nobody opens the form again
                _judged(app, str(exc))
            raise


def start(career_ops, row: dict, *, owner: bool = False, wait: float = 0, again: bool = False, on_step=None, **kit) -> dict:
    """`read_form`, and for a form that isn't ruled out the role's kit, built or brought
    up to date (which may cost AI calls), and its files put in the application."""
    on_step = on_step or (lambda label: None)
    on_step("Reading the employer's form")
    app = read_form(career_ops, row, owner=owner, wait=wait, again=again, theirs=True)
    if app["state"] == BY_HAND:
        return app
    co = Path(career_ops)
    built = apply_kit.build(co, ROOT, row, hosted=owner, public_only=owner, on_step=on_step, **kit)
    if not built["built"]:
        raise Refused(" ".join(built["notes"]))
    return with_kit(co, row, app, owner=owner, wait=wait)


def with_kit(career_ops, row: dict, app: dict, *, owner: bool = False, wait: float = 0) -> dict:
    """Put the role's kit, as it is now, in an application whose form was read. Refused
    when somebody else has changed it since `app` was read."""
    return _put_in(career_ops, row, app, "", owner=owner, wait=wait)


def for_auto(career_ops, row: dict, app: dict, since: str, tick: str = "", *, owner: bool = False, wait: float = 0) -> dict:
    """`with_kit` for one that may go by itself (`needs_nobody`): the person's own résumé,
    no letter and none of the kit's drafts, so nothing in it was written by an AI but answers
    they approved, and there need be no kit. With a `tick` (`ai_since`, which of the person's
    ticks for AI writing it is under) the kit's files go, and its drafts, all marked
    (`applications.unread`); none is kept when nothing of an AI's goes after all. `since` is
    its stamp, the switch-on of Auto it was got ready under (`applications.auto`): only the
    daily run gives one, and nothing goes by itself without. One that was sent before and
    turned away gets neither."""
    if app.get("tries"):
        since = tick = ""
    return _put_in(career_ops, row, app, since, ai=tick, owner=owner, wait=wait)


def _put_in(career_ops, row: dict, app: dict, since: str, *, owner: bool, wait: float, ai: str = "") -> dict:
    co = Path(career_ops)
    with applications.one_at_a_time(wait):
        rules = read_rules()
        applications.refuse_if_sent(app["id"])
        job = _role(rules, _on_board(_rows(co), app))
        app.update(auto=since, with_ai=ai, parked=False)
        _copy_files(co, row, job, app, owner=owner)
        barred, items = _look(co, rules, job, app)
        if ai and not any(i["unread"] for i in items):
            app.update(with_ai="", files={which: kept for which, kept in app["files"].items() if not kept["ai"]})
        return _judged(app, barred)


def prepare(career_ops, row: dict, *, wait: float = 0, on_step=None, **how) -> dict:
    """`start`, and the form filled in when nothing in it is the person's to answer."""
    app = start(career_ops, row, wait=wait, on_step=on_step, **how)
    if app["state"] != OPEN or unanswered(app, sort_out(career_ops, job_for_row(row), app)):
        return app
    if on_step:
        on_step("Filling in the form")
    return fill_in(career_ops, app, wait=wait)


def _jd(co: Path, job) -> str:
    return cover_letters.jd_for_job(co, None, job, limit=None, fetch=False)[0]


def accept_notices(career_ops, app: dict, asks: list[dict] | None = None) -> None:
    """Agree to the privacy notices among the lines this form has them agree to (`asks`,
    or the ones it had), when they said once that they may be, and take that back when
    they did. Nothing is saved."""
    once = {a["text"] for a in app["asks"] if a.get("usual")}
    may, app["asks"] = usual_answers.read(career_ops).facts.get("privacy"), [dict(a) for a in (app["asks"] if asks is None else asks)]
    for ask in app["asks"]:
        ask["usual"] = bool(may) and ask["why"] == "agree" and wordings.privacy_notice(ask["text"], app["about"]["company"])
    agreed = [a["text"] for a in app["asks"] if a["usual"] or a["text"] in app["agreed"] and a["text"] not in once]
    if set(agreed) != set(app["agreed"]):
        app["agreed"] = agreed


def _look(co: Path, rules: Rules, job, app: dict) -> tuple[str, list[dict]]:
    """Put the form as it was last read to the rules. (why it is the person's to do by
    hand, or "", its questions sorted out). Nothing is saved. Before the kit is in, a
    file the form insists on is no reason, since the kit brings it, and nor is
    self-identification: they can still save answers for that."""
    barred, asks = _checks(co, rules, job, _jd(co, job), app)
    accept_notices(co, app, asks)
    items = sort_out(co, job, app)
    stops = [i for i in items if i["state"] == STOPS and (app["kit"] or not (i["kind"] == "file" or i["self_id"]))]
    app["only_self_id"] = bool(stops) and not barred and all(i["self_id"] for i in stops)
    if stops and not barred:
        barred = ("It insists on self-identification: " if app["only_self_id"] else
                  "It asks for something the form filler can't give it: ") + "; ".join(i["label"] for i in stops) + "."
    return barred, items


def needs_nobody(career_ops, row: dict, app: dict, *, ai: bool = False, due=(), owner: bool = False) -> bool:
    """Would a form that was read leave nothing to the person, with their own résumé, no
    letter and no drafts, or with `ai` the kit's? `due` is the parts of the kit still to come,
    which cost (`apply_kit.due`): each counts as there, and every question an AI may answer as
    answered. Asked before anything is put in it, and nothing is saved."""
    job, trial = job_for_row(row), {**app, "auto": "asked", "with_ai": ai, "kit": True}
    trial["files"] = {which: {} for which in {which for which, *_ in _files(career_ops, row, job, trial, owner=owner)} | ({*due} - {"answers"})}
    barred, items = _look(Path(career_ops), read_rules(), job, trial)
    if "answers" in due:
        items = [i for i in items if not (i["state"] in (NEEDED, DRAFT) and form_answers.may_draft(i))]
    return any(i["kind"] == "file" and i["answer"] == "resume" for i in items) and not barred and not unanswered(trial, items)


def look_again(career_ops, row: dict, app: dict) -> tuple[str, str, bool]:
    """One that is filled in, by today's rules, answers and files: (why it is the person's
    to do by hand, or "", what in it is left for them, or "", whether filling it in again
    would come to anything else). Nothing is saved."""
    co, job, now = Path(career_ops), job_for_row(row), {**app}
    barred, items = _look(co, read_rules(), job, now)
    left = next((a["text"] for a in now["asks"] if a["text"] not in now["agreed"]),
                next((f"It asks “{i['label']}”, which needs an answer from you." for i in items
                     if i["state"] == NEEDED or i["state"] == DRAFT and not app.get("with_ai")), ""))     # that one is written and checked again
    return barred, left, (bool(barred or left) or applications.digest(now) != applications.digest(app) or not fits(app, items)
                          or outdated(co, row, job, app, only_files=True))


def _judged(app: dict, barred: str, why: str = "") -> dict:
    app.update(approved="", by_rule=bool(barred))
    return applications.save(app, BY_HAND if barred else OPEN, barred or why)


def still_by_hand(career_ops, row: dict, app: dict) -> bool:
    """Would today's settings, profile and answers leave this form to the person too?
    One that its own page, or the employer's site, ruled out stays that way. A file it
    insists on may be in the kit by now."""
    if not app.get("by_rule"):                   # as one is that was ever sent
        return True
    try:
        job = job_for_row(row)
        now = {which: {} for which, *_ in _files(career_ops, row, job, app, owner=owner_mode())}
        return bool(_look(Path(career_ops), read_rules(), job, {**app, "files": now})[0])
    except Refused:
        return True


def fill_in(career_ops, app: dict, *, wait: float = 0) -> dict:
    """Fill in the form with what there is, with the network cut, and take its picture.
    The record comes back `ready`, `open` when something is still the person's to answer,
    or `by hand`."""
    co = Path(career_ops)
    with applications.one_at_a_time(wait):
        applications.refuse_if_stopped()
        rules = read_rules()
        applications.refuse_if_sent(app["id"])
        applications.refuse_if_changed(app)
        if not app.get("kit"):
            raise Refused("Getting this application ready was cut short. Start it again.")
        job = _role(rules, _on_board(_rows(co), app))
        for _ in range(ROUNDS):
            barred, items = _look(co, rules, job, app)
            if barred or unanswered(app, items):
                return _judged(app, barred)
            app["answers"], app["blank"], app["unread"] = _filled(items)
            events = _run(app, "prepare", answers=app["answers"], blank=app["blank"])
            done, form = events["done"], events.get("form")
            if form and form["seen"] != app["seen"]:
                _take(app, form)
            elif done["outcome"] == form_runner.PREPARED:
                app.update(added=events["held"]["added"], held=events["held"]["held"], later=events["held"]["later"], approved="")
                _picture(app, "filled.jpg", events["held"])
                return applications.save(app, READY)
            elif done["why"] == "unanswered":    # what it asks now that the others are answered
                for q in done["detail"]:
                    app["form"] = [{**was, "required": q["required"]} if was["key"] == q["key"] else was for was in app["form"]]
                    if q["key"] not in [was["key"] for was in app["form"]]:
                        app["extra"] = [was for was in app["extra"] if was["key"] != q["key"]] + [q]
            elif done["why"] == "gone" and app["extra"]:
                app["extra"] = [q for q in app["extra"] if q["key"] not in [d["key"] for d in done["detail"]]]
            else:
                return _stopped(app, done)
        return applications.save(app, BY_HAND, "The form kept changing as it was filled in.")


def filler_down(why: str) -> bool:
    """Did the form filler itself fail, which is no fault of the form's?"""
    return why.startswith((form_runner.WHY["browser"], NO_ANSWER))


def no_fault(why: str) -> bool:
    """Did a yes come to nothing for a reason that says nothing of the application: the
    person's own hand (which gives none when they changed an answer), its turn or the day's
    room that wasn't there, or the form filler?"""
    return (why in ("", *THEIR_HAND, applications.ANSWERS_CHANGED, applications.AUTO_OFF, applications.AI_OFF, applications.BUSY, applications.LOST)
            or why.startswith(applications.PAUSED) or applications.AT_LIMIT in why or filler_down(why))


def send(career_ops, app_id: str, *, wait: float = 0, code=None, last_look=None) -> dict:
    """Send an approved application, once. The record comes back `applied`,
    `unconfirmed`, `by hand` (the employer's site said no, or stopped it), or `open` when
    the form has changed since it was approved and has to be looked at again. Refused
    when anything else keeps it from going: the record then says so, and the yes is spent.
    `code(app)` gets the person's code when the employer's site has emailed them one
    (`app["code"]` says where to, how long it is and until when), "" when none came in
    time, and may refuse; without it such a form is theirs to finish by hand.
    `last_look(career_ops, app)` is asked once, when the form is filled in and about to go,
    and stops it by raising: Auto's own rules, which a yes of the person's is not held to."""
    def still_wanted() -> None:
        applications.refuse_if_sent(app_id)
        app = applications.load(app_id) or {}
        if app.get("state") != APPROVED:
            raise Refused(app.get("why") or TOOK_BACK)
    try:
        with applications.one_at_a_time(wait, still_wanted):
            return _send(Path(career_ops), app_id, code, last_look)
    except BaseException as exc:
        said, why = isinstance(exc, Refused), ""
        with contextlib.suppress(Refused, OSError), applications.changing:
            app = applications.load(app_id)
            if app and app["state"] == APPROVED and not applications.sent_at(app_id):
                applications.withdraw(app, "It was stopped before it was sent." if not said else
                                      applications.HELD_BACK if str(exc) == applications.STOPPED else str(exc))
            why = app["why"] if app and said and app["state"] == READY else ""
        if why:                                  # taken back meanwhile, say: one reason, wherever it is read
            raise Refused(why) from None
        raise


def _send(co: Path, app_id: str, code=None, last_look=None) -> dict:
    applications.refuse_if_stopped()
    rules, app = read_rules(), applications.load(app_id)
    if app is None:
        raise Refused("There is no such application.")
    applications.refuse_if_sent(app["id"])
    if app["state"] != APPROVED or app["approved"] != applications.digest(app):
        raise Refused("This application hasn't been approved as it stands.")
    applications.refuse_if_full(rules.per_day)
    job = _role(rules, _on_board(_rows(co), app))
    barred, items = _look(co, rules, job, app)   # by today's rules
    if barred or unanswered(app, items):
        return _judged(app, barred, "It wasn't sent: there is something here that needs an answer from you first.")
    if app["approved"] != applications.digest(app):
        applications.withdraw(app, "What you said yes to has changed since you approved it. Look at it again first.")
        raise Refused(app["why"])

    def still_right() -> Rules:
        """The last moment: whatever the person changed since is what counts."""
        now = read_rules()
        _role(now, _on_board(_rows(co), app))
        if never_apply.matches(app["about"]["company"], now.never):
            raise Refused(never_apply.REFUSAL.format(company=app["about"]["company"]))
        return now

    def ready(event: dict) -> None:
        now = still_right()
        app["held"] = event["held"]
        _picture(app, "filled.jpg", event)
        if last_look:                            # here only: once a code is wanted, this one counts towards the day itself
            last_look(co, app)
        applications.begin(app, now.per_day)

    def wanted(event: dict) -> str:
        """Get the person's code. The record says it is waiting for as long as it is certain
        that the employer's site hasn't taken the application, and not a moment longer."""
        until = datetime.now().astimezone() + timedelta(seconds=min(event["seconds"], form_runner.CODE_SECONDS))
        app["code"] = {"to": event["to"], "length": event["length"], "wrong": event["wrong"],
                       "until": until.isoformat(timespec="seconds")}
        applications.still_here()
        applications.save(app, CODE)
        if said := code(app):
            still_right()
            with applications.changing:          # the switch is thrown before this, or finds it on its way
                if applications.stopped():
                    raise Refused(STOPPED_WAITING)
                applications.still_here()
                applications.save(app, SENDING)
        return said
    try:
        done = _run(app, "send", ready=ready, code=code and wanted, answers=app["answers"], blank=app["blank"], seen=app["seen"],
                    added=app["added"], hidden_check="send" if rules.hidden_check else "stop")["done"]
    except BaseException as exc:
        if app["state"] == SENDING:              # Ctrl-C, say, after it was told to go
            applications.save(app, UNCONFIRMED, applications.CUT_OFF)
        elif app["state"] == CODE:
            applications.save(app, BY_HAND, str(exc) if isinstance(exc, Refused) else applications.CUT_OFF_WAITING)
        raise
    return _ended(co, app, done)


# ── the code from their email ────────────────────────────────────────────────

_codes: dict[str, queue.SimpleQueue] = {}        # by application: where this board's sends wait for the person's code


def code_from_board(app: dict) -> str:
    """The code the person enters on the board (`enter_code`), or "" when none came in time."""
    until = datetime.fromisoformat(app["code"]["until"])
    mine = _codes[app["id"]] = queue.SimpleQueue()
    try:
        while datetime.now().astimezone() < until:
            if applications.stopped():
                raise Refused(STOPPED_WAITING)
            with contextlib.suppress(queue.Empty):
                if said := mine.get(timeout=0.5):
                    return said
                raise Refused(RATHER_BY_HAND)
        return ""
    finally:
        del _codes[app["id"]]


def read_code(app: dict, said: str) -> str:
    """The code in what they typed or pasted. Refused when it can't be one."""
    code, length = re.sub(r"[\s-]", "", said), app["code"]["length"]
    if not (code.isascii() and code.isalnum() and len(code) == length):
        raise Refused(f"The code in the email has {length} letters and digits. This has {len(code)}."
                      if len(code) != length else "The code in the email has only letters and digits.")
    return code


def enter_code(app: dict, said: str) -> None:
    """Hand over the person's code, or "" when they would rather finish it by hand. Back
    once the record says what became of it, which takes a moment. The code is kept nowhere."""
    waiting = _codes.get(app["id"])
    if app["state"] != CODE or waiting is None:
        raise Refused("The form isn't waiting for a code any more. Open the application again.")
    waiting.put(read_code(app, said) if said.strip() else "")
    until = time.monotonic() + 5
    while time.monotonic() < until and (applications.load(app["id"]) or {}).get("state") == CODE:
        time.sleep(0.05)


# ── how it ended ─────────────────────────────────────────────────────────────


def _ended(co: Path, app: dict, done: dict) -> dict:
    app["said"] = done.get("page") or ""
    outcome = done.get("outcome")
    if outcome == form_runner.CONFIRMED:
        applications.save(app, APPLIED)
        app["on_board"] = _mark_applied(co, app)
        applications.save(app)
    elif outcome == form_runner.UNCONFIRMED or app["state"] == SENDING and outcome != form_runner.NOT_SENT:
        applications.save(app, UNCONFIRMED, _why(done))      # told to go, and anything but a plain no
    elif app["state"] in (SENDING, CODE):        # told to go, and the employer's site said no
        applications.save(app, BY_HAND, _why(done))
    elif done["why"] in _LOOK_AGAIN:
        app["approved"] = ""
        looked = [a["find"] for q in done.get("detail") or [] if (a := app["answers"].get(q.get("key")) or {}).get("find")]
        applications.save(app, OPEN, _why(done) + (_NO_SUCH_TOWN.format(looked[0]) if looked and done["why"] == "no_option" else ""))
    else:
        _stopped(app, done)
    try:
        _picture(app, "sent.jpg", done)
    except OSError as exc:                       # how it ended is on record, and that is what counts
        print(f"[apply] the last picture was not kept ({type(exc).__name__})")
    return app


def _mark_applied(co: Path, app: dict) -> bool:
    """Show the role as Applied on the board, wherever its row is by now."""
    try:
        rows = _rows(co)
        row = _on_board(rows, app)
        if row["status_canonical"] != "Evaluated":
            return False
        data.record_row_status(rows, row, "Applied", note=data.by_hand_note_for(row["notes"], "Applied") or None)
        return True
    except Exception as exc:                     # noqa: BLE001 - it was sent, and that is on record
        print(f"[apply] the board was not updated ({type(exc).__name__})")
        return False


# ── at a terminal ────────────────────────────────────────────────────────────

def _row(career_ops, num: str) -> dict:
    row = next((r for r in state_sync.board_rows(Path(career_ops) / "data" / "applications.md") if r["num"] == num), None)
    if row is None:
        raise Refused(f"There is no role numbered {num} on this computer's board.")
    return row


def _put(item: dict, ask) -> str | None:
    """Ask one question. The answer, "" to leave it alone, or None to stop here."""
    print(f"\n{item['label']}{' (optional)' if not item['required'] else ''}")
    if item["after"]:
        print(f"  (about: {item['after']})")
    if item["hint"]:
        print(f"  {item['hint']}")
    if note := (item["near"] or {}).get("text") or item["note"]:
        print(f"  {note}")
    for n, option in enumerate(item["options"], 1):
        print(f"  {n}. {option}")
    if item["state"] == DRAFT:
        print(f"  Drafted: {item['answer']}\n  From your profile: {item['basis']}")
    how = "a number" + (", or several with commas" if item["kind"] == "choices" else "") if item["options"] else "your answer"
    enter = "Enter for the draft" if item["state"] == DRAFT else "Enter to stop here" if item["required"] else "Enter to leave it blank"
    said = ask(f"  {how}, {enter}" + (", - to leave it blank" if item["state"] == DRAFT and not item["required"] else "") + ": ").strip()
    if not said:
        return item["answer"] if item["state"] == DRAFT else None if item["required"] else ""
    if said == "-" and not item["required"]:
        return ""
    if item["options"]:
        picked = [p.strip() for p in said.split(",")]
        if all(p.isdigit() and 0 < int(p) <= len(item["options"]) for p in picked):
            return "\n".join(item["options"][int(p) - 1] for p in picked)
    return said


def _ask_open(career_ops, job, app: dict, ask) -> bool:
    """Everything only the person can answer, one at a time. False when they stop."""
    for text, why in [(a["text"], a["why"]) for a in app["asks"] if a["text"] not in app["agreed"]]:
        print("\nCheck this first:" if why == "first" else "\nSending the form means you agree to this:")
        print(f"  {text}")
        if ask('  Type "yes" to go on, Enter to stop here: ').strip().lower() != "yes":
            return False
        agree(app, text)
    for item in sort_out(career_ops, job, app):
        while item["state"] in (NEEDED, DRAFT):
            said = _put(item, ask)
            if said is None:
                return False
            try:
                answer(career_ops, job, app, item, said)
                break
            except Refused as exc:
                print(f"  {exc}")
    return True


def as_sent(app: dict, item: dict) -> str | None:
    """What the form gets for a question, read from what is approved and sent, or None
    where it is left blank."""
    got = app["answers"].get(item["id"])
    if got is None:
        return None
    return app["files"][got["file"]]["name"] if "file" in got else got.get("find") or got.get("text") or "; ".join(got["pick"])


def attached(app: dict) -> list[dict]:
    """The files the form is given: a letter it has no place for is not one."""
    return [app["files"][a["file"]] for a in app["answers"].values() if "file" in a]


UNREAD = " (written by AI, not read by you)"


def _show(app: dict, items: list[dict]) -> None:
    where = applications.folder(app["id"])
    about, unread = app["about"], applications.unread(app) if app.get("with_ai") else []
    print(f"\n{about['title']} at {about['company']}{', ' if about['place'] else ''}{about['place']}\n{app['url']}\n")
    for n, item in enumerate(items, 1):
        if held := as_sent(app, item):
            print(f"{n:4}. {item['label']}{UNREAD if item['id'] in unread else ''}\n      {held}")
    if blank := [f"{item['label']} ({n})" for n, item in enumerate(items, 1) if item["id"] in app["blank"]]:
        print(f"\nLeft blank: {', '.join(blank)}")
        if any(i["self_id"] and i["id"] in app["blank"] for i in items):
            print("  To have self-identification filled in: python -m pipeline.apply_form answers")
    usual = {a["text"] for a in app["asks"] if a.get("usual")}
    for text in app["agreed"]:
        print(f"\n{'Accepted for you, as you chose' if text in usual else 'You said yes to'}: {text}")
    for kept in attached(app):
        print(f"\n{kept['label']}: {(where / kept['path']).as_uri()}" + (f"\n  {kept['note']}" if kept["note"] else ""))
    print(f"\nThe form, filled in: {(where / 'filled.jpg').as_uri()}")
    if app["later"]:
        print("Your files and city go in as it is sent, so the picture doesn't show them.")
    if app["check"] != "off":
        print("This form checks for bots out of sight. The employer's site may email you a code first, which you "
              "enter here. If it stops it in any other way, the rest is yours by hand.")


_ENDED = {
    APPLIED: "Sent. The employer's confirmation page came up.",
    UNCONFIRMED: "It may have been sent, and the employer's site didn't confirm it. Look for their email. "
                 "It is not sent again.",
    BY_HAND: "This one is yours to do by hand, with its apply kit.",
    OPEN: "Nothing was sent. Run this again to look at it as it is now.",
}


def _said(app: dict) -> int:
    print(f"\n{_ENDED[app['state']]}" + (f"\n{app['why']}" if app["why"] else ""))
    if applications.wanted_a_code(app):
        print(f"Or try it again, with a new code: python -m pipeline.apply_form {app['num']}")
    if app["state"] == BY_HAND and app.get("only_self_id"):
        print(f"To have it filled in, save your answers: python -m pipeline.apply_form self-id {app['num']}")
    if app["state"] == APPLIED:
        print("It is marked Applied on this computer's board. Press Push there to update your other copies."
              if app.get("on_board") else "The board wasn't updated: mark the role Applied there yourself.")
    return 0 if app["state"] == APPLIED else 1


def _ask_code(app: dict, ask) -> str:
    code = app["code"]
    print("\nThe employer's site didn't take that code. Check it against the email." if code["wrong"] else
          f"\nThe employer's site wants to know that a person is sending this, and has emailed a code to "
          f"{code['to'] or 'the address on your application'}.\nThe form stays open until {code['until'][11:16]}.")
    while said := ask("  The code, or Enter to finish this one by hand: ").strip():
        try:
            return read_code(app, said)
        except Refused as exc:
            print(f"  {exc}")
    raise Refused(RATHER_BY_HAND)


def _ask_again(career_ops, row: dict, job, ask) -> bool:
    """Whether the person wants one that wanted a code sent once more. Refused when not."""
    app_id = applications.id_of(address(career_ops, job)) if job else ""
    app = applications.load(app_id) if app_id else None
    if not (app and applications.sent_at(app_id) and applications.wanted_a_code(app)):
        return False
    applications.refuse_if_stopped()
    _role(read_rules(), row)
    print(f"The employer's site turned this application away ({applications.sent_at(app_id)[:10]}), as it wanted the code from "
          "your email.\nIf you try again, you are asked for the new code here.")
    if ask('  Type "again" to start it again, Enter to leave it: ').strip().lower() != "again":
        raise Refused("Left as it was. It is yours to do by hand, with its apply kit.")
    return True


def apply_to(career_ops, num: str, ask=input) -> int:
    """The whole of one application, with the person at the keyboard."""
    row = _row(career_ops, num)
    job = job_for_row(row)
    again = _ask_again(career_ops, row, job, ask)
    print("Reading the form, then bringing the apply kit up to date. This can take a few minutes.")
    app = start(career_ops, row, again=again)
    print(f"The form: {app['url']}")
    while True:
        if app["state"] == OPEN:
            if not _ask_open(career_ops, job, app, ask):
                print("\nLeft for later. Your answers so far are kept, and nothing was sent.")
                return 0
            print("\nFilling in the form. Nothing is sent.")
            app = fill_in(career_ops, app)
            continue
        if app["state"] != READY:
            return _said(app)
        items = sort_out(career_ops, job, app)
        shown = applications.digest(app)
        _show(app, items)
        said = ask('\nType "send" to send it, a number to change that answer, or Enter to leave it for later: ').strip().lower()
        if said == "send":
            applications.approve(app, shown)
            print("\nSending it.")
            return _said(send(career_ops, app["id"], code=lambda app: _ask_code(app, ask)))
        if not said:
            print("Left for later. Nothing was sent.")
            return 0
        if said.isdigit() and 0 < int(said) <= len(items):
            item = items[int(said) - 1]
            try:
                new = _put({**item, "state": NEEDED, "note": ""}, ask)
                if new is not None:
                    answer(career_ops, job, app, item, new)
                    app = fill_in(career_ops, app)
            except Refused as exc:
                print(f"  {exc}")


def save_self_id(career_ops, num: str, ask=input) -> int:
    """Save the person's own answers to a form's self-identification questions. Used for
    the same question on any form, and kept out of every AI prompt."""
    row = _row(career_ops, num)
    app, job = read_form(career_ops, row), job_for_row(row)
    if not app.get("form"):
        return _said(app)
    items = [i for i in sort_out(career_ops, job, app) if i["self_id"]]
    if not items:
        print("That form asks no self-identification questions.")
        return 0
    print("\nYour answers are kept on this computer, never shown to an AI, and filled in wherever a form asks "
          "the same question. Declining is an answer too. Leave one empty and forms that allow it stay blank.")
    said = {}
    for item in items:
        while True:
            said[item["id"]] = _put({**item, "state": NEEDED, "required": False, "note": ""}, ask) or ""
            if not said[item["id"]] or _fits(said[item["id"]], item):
                break
            print("  Choose one of the form's own answers.")
    print(f"\nSaved. {keep_self_id(app, items, said)} answer(s) are filled in from now on.")
    return 0


def _choice(ask, choices, now: str) -> str:
    """One of `choices` ((value, words)...) by its number; "" for none of them, and what
    was there when they press Enter."""
    for n, (_, words) in enumerate(choices, 1):
        print(f"  {n}. {words}")
    while said := ask(f"  a number{f' [{dict(choices)[now]}]' if now in dict(choices) else ''}: ").strip():
        if said == "-":
            return ""
        if said.isdigit() and 0 < int(said) <= len(choices):
            return choices[int(said) - 1][0]
        print("  Choose one of the numbers, or - for none.")
    return now


def usual(career_ops, ask=input) -> int:
    """Go through the person's usual answers at the keyboard."""
    print("Forms ask these again and again. Answer once and every form that asks gets your answer.\n"
          "Enter keeps what is there, - empties it, and one you leave empty is asked on each form.")
    missed = []
    for n in range(len(usual_answers.FACTS)):
        fact = usual_answers.page(career_ops)[n]             # what was just saved may word this one
        print(f"\n{fact['ask']}" + (f"\n  {fact['note']}" if fact["note"] else ""))
        if fact["first"]:
            print(f"  {fact['first']}")
            continue
        if fact["suggested"]:
            print("  What is there is from your setup. Enter saves it as your answer, - leaves it out.")
        was, said = fact["value"] or fact["suggested"] or {}, {}
        for f in fact["fields"]:
            now, label = was.get(f["name"], ""), f["label"]
            if f["kind"] == "choice":
                print(f"  {label}:" if label else "", end="\n" if label else "")
                said[f["name"]] = _choice(ask, f["choices"], now)
            elif f["kind"] == "tick":
                got = ask(f"  {label}? yes or no{' [yes]' if now else ''}: ").strip().lower()
                said[f["name"]] = bool(now) if not got else got in ("y", "yes")
            else:
                got = ask(f"  {label}{f' [{now}]' if now else ''}: ").strip()
                said[f["name"]] = now if not got else "" if got == "-" else got
        try:
            if any(said.values()):
                if said != fact["value"]:
                    usual_answers.save(career_ops, fact["id"], said)
            elif fact["value"]:
                usual_answers.save(career_ops, fact["id"], None)
        except Refused as exc:
            print(f"  Not saved. {exc}")
            missed.append(fact["ask"])
    print("\nSome employers ask these for their diversity records. They are never guessed and never shown to an AI.")
    said = {}
    for item in about_you():
        print(f"\n{item['ask']}")
        if (now := _choice(ask, item["choices"], item["value"])) != item["value"]:
            said[item["name"]] = now
    save_about_you(said)
    print(f"\nSaved, except: {' '.join(missed)} Run this again to answer that." if missed else "\nSaved.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", help="a role's number on the board, or list, stop, resume, answers, self-id")
    ap.add_argument("num", nargs="?", default="", help="the role's number, for self-id")
    args = ap.parse_args(argv)
    try:
        if args.what == "stop":
            on_its_way = applications.stop()
            print("Stopped. Nothing is filled in or sent until: python -m pipeline.apply_form resume")
            if on_its_way:
                print("One was already on its way to the employer and can't be called back.")
        elif args.what == "resume":
            applications.resume()
            print("Switched back on.")
        elif args.what == "list":
            for app in applications.everything():
                print(f"{(app.get('sent_at') or app['history'][-1]['at'])[:10]}  {app['state']:<12} {app['company']}: {app['role']}"
                      + (f"\n    {app['why']}" if app.get("why") else ""))
            print(f"{applications.sent_today()} sent today." + (" Applications are stopped." if applications.stopped() else ""))
        elif args.what == "answers":
            return usual(career_ops_dir())
        elif args.what == "self-id" and args.num.isdigit():
            return save_self_id(career_ops_dir(), args.num)
        elif args.what.isdigit():
            return apply_to(career_ops_dir(), args.what)
        else:
            ap.error("give a role's number, or list, stop, resume, answers, or self-id and a number")
    except Refused as exc:
        print(exc)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nStopped here. `python -m pipeline.apply_form list` says whether anything was sent.")
        return 1
    return 0


if __name__ == "__main__":
    line_buffer_stdout()

    load_board_dotenv(ROOT)
    sys.exit(main())
