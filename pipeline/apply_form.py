"""Fill in an employer's application form, show the person what it holds, and send it
when they say so.

    python -m pipeline.apply_form 123           the role numbered 123 on the board
    python -m pipeline.apply_form list          what was filled in and sent
    python -m pipeline.apply_form stop | resume the switch that holds everything
    python -m pipeline.apply_form self-id 123   save answers to that form's
                                                self-identification questions

This decides; pipeline/form_runner.py fills in, and pipeline/applications.py keeps the
record. No AI runs here: answers come from the profile, from what the person has
approved, and from the kit's drafts, which wait for their yes. Before anything is sent:

- the employer is not on the never-apply list, which must be there and readable;
- neither the posting nor the site's terms turn automation away;
- every question that must be answered is, by an answer the person approved. What only
  they can say (`form_answers.whose`) they say for this one application;
- every line that has them agree to something, on the form or in the posting, was shown
  to them whole and got a yes of its own, and so did every reason to ask first;
- the form is the one they approved, today's limit isn't reached, and the switch is on.

A form that asks for a login, an identity number, a code or a bot check to be solved
is the person's to fill in. So is one that insists on self-identification, unless they
saved their answers for it; an optional block of it is left blank."""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from pipeline import (applications, apply_kit, apply_mode, cover_letters, employer_posting, form_answers,
                      form_runner, kit_files, never_apply, places, search_config, state_sync)
from pipeline._batch_common import _employer_tokens, companies_match_ignoring_corporate_form
from pipeline.applications import (APPLIED, APPROVED, BY_HAND, OPEN, READY, SENDING, UNCONFIRMED, Refused)
from pipeline.app import data
from pipeline.role_select import job_for_row
from pipeline.screen import posting_key
from pipeline.stdio import line_buffer_stdout
from pipeline.tracker_layout import career_ops_dir

ROOT = Path(__file__).resolve().parent.parent
RUNNER = (sys.executable, "-m", "pipeline.form_runner")
PER_DAY = 5
ROUNDS = 6                       # a form that asks more as it is filled in is filled in again

# A run that ended for one of these says nothing about the form: it may be tried again.
_TRY_AGAIN = ("bad_job", "browser", "broke", "slow", "not_loaded", "no_go", "upload")
# The form is not the one that was approved, or no longer takes an answer.
_LOOK_AGAIN = ("changed", "unanswered", "gone", "no_option", "two_options")
_NO_BROWSER = (" It needs Playwright (pip install -r requirements-forms.txt) and a Chromium, "
               "which setup.sh installs, or Chrome.")


# ── the person's rules ───────────────────────────────────────────────────────

@dataclass(frozen=True)
class Rules:
    never: tuple[str, ...]
    per_day: int = PER_DAY
    hidden_check: bool = False   # may a form that checks for bots out of sight be sent?


def read_rules(root: Path | None = None) -> Rules:
    """The never-apply list and the `applications` settings, from every search config in
    effect, the more cautious where two differ. Refused when one can't be read or has no
    never-apply list to go by: nothing is sent on a guess that there is none."""
    import yaml
    root = root or search_config.ROOT
    never, days, hidden = None, [], []
    paths = [root / search_config.SHARED_SEARCH_CONFIG, root / search_config.LOCAL_SEARCH_CONFIG,
             search_config.resolve_search_config(None, root)]
    for path in dict.fromkeys(p.resolve() for p in paths):
        if not path.exists():
            continue

        def wrong(what: str) -> Refused:
            return Refused(f"{what} in {path.name} can't be read, so nothing is filled in until it is put right.")
        try:
            cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            section, own = cfg.get("filter") or {}, cfg.get("applications") or {}
            names, limit, check = section.get(never_apply.KEY), own.get("per_day"), own.get("hidden_check")
        except (OSError, ValueError, AttributeError, yaml.YAMLError):
            raise wrong("The settings") from None
        if names is not None:
            names = [names] if isinstance(names, str) else names
            if not isinstance(names, list) or any(not isinstance(n, str) or not never_apply._words(n) for n in names):
                raise wrong("The never-apply list")
            never = (never or []) + names
        if limit is not None:
            if type(limit) is not int or limit < 0:
                raise wrong("applications: per_day")
            days.append(limit)
        if check is not None:
            if check not in ("send", "stop"):
                raise wrong("applications: hidden_check (send or stop)")
            hidden.append(check == "send")
    if never is None:
        raise Refused("Say which employers you never want to apply to first: add never_apply under filter "
                      "in config/search.yml, one name to a line, or never_apply: [] for none.")
    return Rules(tuple(dict.fromkeys(never)), min(days, default=PER_DAY), bool(hidden) and all(hidden))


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

_BY_APPLYING = re.compile(
    r"\bby (?:clicking|selecting|checking|agreeing|submitting|applying|typing|signing|completing|sending|providing)\b"
    r"[^.!?\n]{0,200}\b(?:you|i|we|candidates?|applicants?)\b[^.!?\n]{0,60}"
    r"\b(?:agree|acknowledge|consent|certif|confirm|understand|accept|authori[sz]e|attest|warrant)\w*", re.I)
_SENTENCE = re.compile(r"(?<!\bInc\.)(?<!\bLtd\.)(?<!\bCorp\.)(?<!\bCo\.)(?<!\bNo\.)(?<!\be\.g\.)(?<!\bi\.e\.)(?<=[.!?])\s+(?=\W?[A-Z])|\n+")


def statements(words: list[str], questions: list[dict]) -> list[str]:
    """What a person agrees to by sending the form, and no question asks: the lines
    beside its button, and "By applying, you agree ..." in the posting."""
    form, *posting = [*words, ""]
    asked = {text for q in questions for text in (q["label"], q["hint"], *(q["options"] or [])) if text}
    for text in sorted(asked, key=len, reverse=True):
        form = re.sub(rf"(?<!\w){re.escape(text)}(?!\w)\s*\*?", "\n", form)
    said = [s for s in _SENTENCE.split(form) if form_answers.whose("", s) == form_answers.CONSENT]
    said += [s for s in _SENTENCE.split("\n".join(posting)) if _BY_APPLYING.search(s)]
    return list(dict.fromkeys(s.strip() for s in said))


def _same_employer(a: str, b: str) -> bool:
    a, b = html.unescape(a), html.unescape(b)
    key = "".join(_employer_tokens(a))
    return bool(key) and key == "".join(_employer_tokens(b)) or companies_match_ignoring_corporate_form(a, b)


def _checks(rules: Rules, job, jd: str, app: dict) -> tuple[str, list[dict]]:
    """(why this is not for the form filler, or "", everything that needs a yes of its
    own). Refused when the form itself turns out to be a never-apply employer's."""
    about, posting = app["about"], " ".join(app["words"][1:])
    if never_apply.matches(about["company"], rules.never):
        raise Refused(never_apply.REFUSAL.format(company=about["company"]))
    system = apply_mode.system_of(app["url"])
    if system and system.quote:
        return f"{system.name}'s terms turn automation away: “{system.quote}”", []
    if said := apply_mode.bars_agents(jd) or apply_mode.bars_agents("\n".join(app["words"])):
        return f"The posting says: “{said}”", []
    if app["check"] != "off" and not rules.hidden_check:
        return form_runner.WHY["hidden_check"], []
    first = [apply_mode.ask_first(job.company, job.role, jd, rules.never),
             apply_mode.ask_first(about["company"], about["title"], posting, rules.never)]
    if not _same_employer(job.company, about["company"]):
        first.append(f"The board says {job.company}, and the form is {about['company'] or 'nobody'}'s.")
    if not employer_posting.same_title(job.role, about["title"]):
        first.append(f"The board says {job.role}, and the form is for {about['title'] or 'no title'}.")
    if job.area:
        first.append(f"It is outside the places you search: {job.area}.")
    for other in applications.everything():
        if (other["id"] != app["id"] and (at := applications.sent_at(other["id"])) and employer_posting.same_title(other["role"], job.role)
                and _same_employer(other["company"], job.company)):
            first.append(f"You applied, or tried to, for this title there ({at[:10]}).")
    return "", [*({"text": t, "why": "first"} for t in dict.fromkeys(filter(None, first))),
                *({"text": t, "why": "agree"} for t in statements(app["words"], app["form"]))]


# ── an answer for each question ──────────────────────────────────────────────

FILLED, BLANK, DRAFT, NEEDED, STOPS = "filled", "blank", "draft", "needed", "stops"


def _in_order(app: dict) -> list[dict]:
    """The form's questions, each that appeared as others were answered after the one
    it is named for (`question_1-freeform`), where there is one."""
    out = list(app["form"])
    for q in app["extra"]:
        at = max((i for i, was in enumerate(out) if q["key"].startswith(was["key"])), default=len(out) - 1)
        out.insert(at + 1, q)
    return out


def _city(career_ops) -> dict | None:
    """What to type in a form's search for a city, and which of its choices will do."""
    from pipeline import handoff
    where = handoff._dsect(handoff._load_yaml_or_empty(Path(career_ops) / "config" / "profile.yml"), "location")
    city, state, country = (str(where.get(k) or "").strip() for k in ("city", "state", "country"))
    if not (city and state and country):
        return None
    states, countries = places.spellings(state, country)
    return {"find": f"{city}, {state}", "accept": sorted(f"{city}, {s}, {c}" for s in states for c in countries)}


def _self_id_answers() -> list[dict]:
    got = (applications._read(applications.DIR / applications.SELF_ID) or {}).get("answers")
    return [a for a in got if isinstance(a, dict)] if isinstance(got, list) else []


def _fits(answer: str, item: dict) -> str:
    """`answer` as this question takes it, or ""."""
    return form_answers._chosen(answer, item) if item["options"] else answer.strip()


def sort_out(career_ops, job, app: dict) -> list[dict]:
    """The form's questions in order, each with its answer and a `state`: filled, blank
    (left alone), draft (the kit's, for them to approve), needed (theirs to answer) or
    stops (nothing the form filler may put there)."""
    questions = _in_order(app)
    items = form_answers.on_form(career_ops, job, [
        {**q, "id": q["key"], "label": q["label"] or " / ".join(q["options"] or []), "options": q["options"] or [],
         "kind": "file" if q["kind"] == "file" else "text" if not q["options"] else "choices" if q["many"] else "choice"}
        for q in questions])
    saved = _self_id_answers()
    for q, item in zip(questions, items):
        item.update(max=q["max"], lookup=q["lookup"], self_id=item["note"] == form_answers.SELF_ID)
        given = app["given"].get(item["id"]) or {}
        given = given if given.get("label") == item["label"] else {}
        status, answer = item["status"], item["answer"] or ""
        state = {"approved": FILLED, "profile": FILLED, "draft": DRAFT}.get(status, NEEDED if q["required"] else BLANK)
        if q["kind"] in ("secret", "unknown"):
            state = STOPS
        elif q["kind"] == "file":
            which = "cover" if re.search(r"cover", f"{q['key']} {q['label']}", re.I) else (
                "resume" if re.search(r"resume|résumé|\bcv\b", f"{q['key']} {q['label']}", re.I) else "")
            answer = which if which in app["files"] else ""
            state = FILLED if answer else STOPS if q["required"] else BLANK
        elif q["lookup"]:
            item["city"] = _city(career_ops) if status == "profile" else None
            state = FILLED if item["city"] else STOPS if q["required"] else BLANK
        elif item["note"] == form_answers.IDENTITY:
            state = STOPS
        elif item["self_id"]:
            mine = next((a for a in saved if form_answers._asks({"question": a.get("question"), "after": a.get("after")}, item)
                         and _fits(str(a.get("answer") or ""), item)), None)
            answer = _fits(mine["answer"], item) if mine else ""
            state = FILLED if mine else STOPS if q["required"] else BLANK
        elif given:
            answer = given["answer"]
            state = (FILLED if _fits(answer, item) else NEEDED) if answer else BLANK if not q["required"] else NEEDED
        if state == FILLED and item["max"] and len(answer) > item["max"]:
            state, item["note"] = NEEDED, f"The form takes {item['max']} characters, and this has {len(answer)}."
        item.update(state=state, answer=answer if state in (FILLED, DRAFT) else "")
    return items


def _for_runner(item: dict) -> dict:
    if item["kind"] == "file":
        return {"file": item["answer"]}
    if item["lookup"]:
        return item["city"]
    return {"pick": item["answer"].split("\n")} if item["options"] else {"text": item["answer"]}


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
    app["given"].pop(item["id"], None)
    if said and item["status"] not in (form_answers.YOURS, form_answers.PROFILE):
        try:
            form_answers.save(job, item, said)
        except form_answers.NotSaved as exc:
            raise Refused(str(exc)) from None
    else:
        app["given"][item["id"]] = {"label": item["label"], "answer": said}
    applications.save(app)


def agree(app: dict, text: str) -> None:
    app["agreed"] = [*app["agreed"], text]
    applications.save(app)


def unanswered(app: dict, items: list[dict]) -> bool:
    return (any(i["state"] in (NEEDED, DRAFT) for i in items)
            or any(a["text"] not in app["agreed"] for a in app["asks"]))


# ── the form filler ──────────────────────────────────────────────────────────

def _run(app: dict, mode: str, *, ready=None, **job) -> dict:
    """One run of the form filler. Its events by name, with `done` always there.
    `ready` is called once the form is filled in to be sent, and what it raises stops
    that: only its return says go."""
    answers = {key: {"file": _attached(app, a["file"])} if "file" in a else a for key, a in (job.pop("answers", None) or {}).items()}
    applications.still_here()
    process = subprocess.Popen(RUNNER, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
                               cwd=ROOT, start_new_session=True)
    clock = threading.Timer(form_runner.MAX_SECONDS + 60, process.terminate)
    clock.start()
    events, told, problem = {}, False, None
    try:
        process.stdin.write(json.dumps({"mode": mode, "url": app["url"], "answers": answers, **job}) + "\n")
        process.stdin.flush()
        for line in process.stdout:
            event = json.loads(line)
            name = event.pop("event")
            events[name] = event
            if name == "ready":
                try:
                    ready(event)
                except Exception as exc:         # noqa: BLE001 - raised again below, once the browser is gone
                    problem = exc
                else:
                    told = True
                    process.stdin.write("go\n")
                process.stdin.close()
    except (OSError, ValueError):
        pass                                     # it died, or said something odd: `done` is missing
    finally:
        clock.cancel()
        if "done" not in events:
            process.terminate()                  # it ends its browser first
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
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
    if done["why"] in _TRY_AGAIN:
        raise Refused(_why(done) + (_NO_BROWSER if done["why"] == "browser" else " Nothing was sent. Try again."))
    return applications.save(app, BY_HAND, _why(done))


def _picture(app: dict, name: str, event: dict) -> None:
    if event.get("picture"):
        (applications.folder(app["id"]) / name).write_bytes(base64.b64decode(event["picture"]))


# ── start, fill in, send ─────────────────────────────────────────────────────

def _address(career_ops, job) -> str:
    """The form of this role, on a hiring system the form filler knows: the employer's
    own posting where it is certainly the same job, else the link the role was found at."""
    posting = employer_posting.saved(career_ops, job)
    links = [posting.url if posting and posting.status == employer_posting.CONFIRMED else "", job.url]
    known = next((link for link in links if applications.id_of(link)), "") or form_answers.form_address(links, job.company)
    return known.split("?")[0].split("#")[0].rstrip("/")


def _copy_files(career_ops, row: dict, job, app: dict) -> None:
    """Put the kit's résumé and letter in the application, as they are now."""
    kit = apply_kit.kit_state(career_ops, ROOT, row, hosted=False)
    app["files"] = {}
    for which in ("resume", "cover"):
        kind = (kit[which]["url"] or "").rsplit("/", 1)[-1]
        found = apply_kit.kit_file(career_ops, ROOT, kit_files.kit_key(job.url, job.role), kind, owner=False) if kind else None
        if found is None:
            continue
        path, media, name = found
        content = path.read_bytes()
        at = applications.folder(app["id"]) / f"{which}{Path(name).suffix}"
        at.write_bytes(content)
        app["files"][which] = {"name": name, "type": media.split(";")[0], "path": at.name,
                               "sha": hashlib.sha256(content).hexdigest(), "note": kit[which]["note"] or "",
                               "label": kit[which].get("label") or "Cover letter"}


def _take(app: dict, form: dict) -> None:
    """Keep a form as it was just read."""
    app.update(form=form["questions"], extra=[], added=[], seen=form["seen"], check=form["check"], words=form["words"],
               about={k: form.get(k) or "" for k in ("company", "title", "place")})


def read_form(career_ops, row: dict) -> dict:
    """Open this role's application and read its form, with no AI and nothing filled in.
    The record comes back `open`, or `by hand` when the form or its page rules it out."""
    applications.refuse_if_stopped()
    rules, co = read_rules(), Path(career_ops)
    job = _role(rules, row)
    url = _address(co, job)
    if not url:
        apply_kit._look_up_employer(co, job, public_only=False, fetch=True)
        url = _address(co, job)
    app_id = applications.id_of(url)
    if not app_id:
        raise Refused("The form filler can't fill in this role's form: so far it knows Greenhouse's, reached from "
                      "a link that is certainly this job's. Use its apply kit.")
    with applications.one_at_a_time():
        app = applications.load(app_id) or {"id": app_id, "given": {}, "agreed": [], "files": {}}
        applications.refuse_if_sent(app["id"])
        app.update(url=url, num=job.num, company=job.company, role=job.role, found=job.url, answers={}, blank=[], approved="")
        applications.save(app, OPEN)
        events = _run(app, "read")
        if "form" not in events or events["done"]["outcome"] != form_runner.READ:
            return _stopped(app, events["done"])
        _take(app, events["form"])
        barred, app["asks"] = _checks(rules, job, _jd(co, job), app)
        return applications.save(app, BY_HAND if barred else OPEN, barred)


def start(career_ops, row: dict) -> dict:
    """`read_form`, and for a form that isn't ruled out the role's kit, built or brought
    up to date (which may cost AI calls), and its files put in the application."""
    app = read_form(career_ops, row)
    if app["state"] == BY_HAND:
        return app
    rules, co = read_rules(), Path(career_ops)
    job = _role(rules, row)
    built = apply_kit.build(co, ROOT, row)
    if not built["built"]:
        raise Refused(" ".join(built["notes"]))
    with applications.one_at_a_time():
        app = applications.load(app["id"])
        applications.refuse_if_sent(app["id"])
        _copy_files(co, row, job, app)
        return _look(co, rules, job, app)[0]


def _jd(co: Path, job) -> str:
    return cover_letters.jd_for_job(co, None, job, limit=None, fetch=False)[0]


def _look(co: Path, rules: Rules, job, app: dict) -> tuple[dict, list[dict]]:
    """Put the form as it was last read to the rules. (the record: `open` or `by hand`,
    its questions sorted out)."""
    barred, app["asks"] = _checks(rules, job, _jd(co, job), app)
    app["agreed"] = [t for t in app["agreed"] if t in [a["text"] for a in app["asks"]]]
    items = sort_out(co, job, app)
    if not barred and (stops := [i for i in items if i["state"] == STOPS]):
        mine = all(i["self_id"] for i in stops)
        barred = ("It insists on self-identification: " if mine else "It asks for something the form filler can't give it: "
                  ) + "; ".join(i["label"] for i in stops) + (
                  f". To have it filled in, save your answers: python -m pipeline.apply_form self-id {app['num']}" if mine else "")
    return applications.save(app, BY_HAND if barred else OPEN, barred), items


def _on_board(co: Path, app: dict) -> dict:
    """This application's row as the board shows it now. Its number may have changed."""
    rows = [r for r in state_sync.board_rows(co / "data" / "applications.md")
            if (r["company"], r["role"]) == (app["company"], app["role"])
            and posting_key(data.extract_url(r["notes"])) == posting_key(app["found"])]
    if len(rows) != 1:
        raise Refused(f"The board has {len(rows) or 'no'} roles for this posting, so it isn't clear which one this is.")
    return rows[0]


def fill_in(career_ops, app: dict) -> dict:
    """Fill in the form with what there is, with the network cut, and take its picture.
    The record comes back `ready`, `open` when something is still the person's to answer,
    or `by hand`."""
    applications.refuse_if_stopped()
    rules, co = read_rules(), Path(career_ops)
    job = _role(rules, _on_board(co, app))
    with applications.one_at_a_time():
        applications.refuse_if_sent(app["id"])
        app["approved"] = ""
        for _ in range(ROUNDS):
            app, items = _look(co, rules, job, app)
            if app["state"] == BY_HAND or unanswered(app, items):
                return app
            app["answers"] = {i["id"]: _for_runner(i) for i in items if i["state"] == FILLED}
            app["blank"] = [i["id"] for i in items if i["state"] == BLANK]
            events = _run(app, "prepare", answers=app["answers"], blank=app["blank"])
            done, form = events["done"], events.get("form")
            if form and form["seen"] != app["seen"]:
                _take(app, form)
            elif done["outcome"] == form_runner.PREPARED:
                app.update(added=events["held"]["added"], held=events["held"]["held"], later=events["held"]["later"])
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


def send(career_ops, app_id: str) -> dict:
    """Send an approved application, once. The record comes back `applied`,
    `unconfirmed`, `by hand` (the employer's site said no, or stopped it), or `open` when
    the form has changed since it was approved and has to be looked at again."""
    applications.refuse_if_stopped()
    rules, co = read_rules(), Path(career_ops)
    with applications.one_at_a_time():
        app = applications.load(app_id)
        if app is None:
            raise Refused("There is no such application.")
        applications.refuse_if_sent(app["id"])
        job = _role(rules, _on_board(co, app))
        if app["state"] != APPROVED or app["approved"] != applications.digest(app):
            raise Refused("This application hasn't been approved as it stands.")
        app, items = _look(co, rules, job, app)  # by today's rules
        if app["state"] == BY_HAND or unanswered(app, items):
            return app
        applications.approve(applications.save(app, READY), app["approved"])

        def ready(event: dict) -> None:
            app["held"] = event["held"]
            _picture(app, "filled.jpg", event)
            applications.begin(app, read_rules().per_day)
        try:
            done = _run(app, "send", ready=ready, answers=app["answers"], blank=app["blank"], seen=app["seen"],
                        added=app["added"], hidden_check="send" if rules.hidden_check else "stop")["done"]
        except Refused:
            applications.save(app, READY)
            raise
        except BaseException:
            if app["state"] == SENDING:          # Ctrl-C, say, after it was told to go
                applications.save(app, UNCONFIRMED, "It was cut off while it was being sent.")
            raise
        return _ended(co, app, done)


def _ended(co: Path, app: dict, done: dict) -> dict:
    _picture(app, "sent.jpg", done)
    app["said"] = done.get("page") or ""
    if done["outcome"] == form_runner.CONFIRMED:
        applications.save(app, APPLIED)
        app["on_board"] = _mark_applied(co, app)
        return applications.save(app)
    if done["outcome"] == form_runner.UNCONFIRMED:
        return applications.save(app, UNCONFIRMED, _why(done))
    if app["state"] == SENDING:                  # told to go, and the employer's site said no
        return applications.save(app, BY_HAND, _why(done))
    app["approved"] = ""
    if done["why"] in _LOOK_AGAIN:
        return applications.save(app, OPEN, _why(done))
    applications.save(app, READY)
    return _stopped(app, done)


def _mark_applied(co: Path, app: dict) -> bool:
    """Show the role as Applied on the board, wherever its row is by now."""
    try:
        row = _on_board(co, app)
        if row["status_canonical"] != "Evaluated":
            return False
        data.record_status_change(co / "data" / "applications.md", row["num"], "Applied", company=app["company"], role=app["role"])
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
    if item["note"]:
        print(f"  {item['note']}")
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


def _show(app: dict, items: list[dict]) -> None:
    where = applications.folder(app["id"])
    print(f"\n{app['about']['title']} at {app['about']['company']}\n{app['url']}\n")
    for n, item in enumerate(items, 1):
        if held := as_sent(app, item):
            print(f"{n:4}. {item['label']}\n      {held}")
    if blank := [f"{item['label']} ({n})" for n, item in enumerate(items, 1) if item["id"] in app["blank"]]:
        print(f"\nLeft blank: {', '.join(blank)}")
        if any(i["self_id"] and i["id"] in app["blank"] for i in items):
            print(f"  To have self-identification filled in: python -m pipeline.apply_form self-id {app['num']}")
    for text in app["agreed"]:
        print(f"\nYou said yes to: {text}")
    for kept in app["files"].values():
        print(f"\n{kept['label']}: {(where / kept['path']).as_uri()}" + (f"\n  {kept['note']}" if kept["note"] else ""))
    print(f"\nThe form, filled in: {(where / 'filled.jpg').as_uri()}")
    if app["later"]:
        print("Your files and city go in as it is sent, so the picture doesn't show them.")
    if app["check"] != "off":
        print("This form checks for bots out of sight. If the employer's site stops it, the rest is yours by hand.")


_ENDED = {
    APPLIED: "Sent. The employer's confirmation page came up.",
    UNCONFIRMED: "It may have been sent, and the employer's site didn't confirm it. Look for their email. "
                 "It is not sent again.",
    BY_HAND: "This one is yours to do by hand, with its apply kit.",
    OPEN: "Nothing was sent. Run this again to look at it as it is now.",
}


def _said(app: dict) -> int:
    print(f"\n{_ENDED[app['state']]}" + (f"\n{app['why']}" if app["why"] else ""))
    if app["state"] == APPLIED:
        print("It is marked Applied on this computer's board. Press Push there to update your other copies."
              if app.get("on_board") else "The board wasn't updated: mark the role Applied there yourself.")
    return 0 if app["state"] == APPLIED else 1


def apply_to(career_ops, num: str, ask=input) -> int:
    """The whole of one application, with the person at the keyboard."""
    row = _row(career_ops, num)
    print("Reading the form, then bringing the apply kit up to date. This can take a few minutes.")
    app, job = start(career_ops, row), job_for_row(row)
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
            return _said(send(career_ops, app["id"]))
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
    kept = _self_id_answers()
    for item in items:
        while True:
            said = _put({**item, "state": NEEDED, "required": False, "note": ""}, ask) or ""
            if not said or _fits(said, item):
                break
            print("  Choose one of the form's own answers.")
        kept = [a for a in kept if not form_answers._asks({"question": a.get("question"), "after": a.get("after")}, item)]
        if said:
            kept.append({"question": item["label"], "after": item["after"], "answer": _fits(said, item)})
    applications._write(applications.DIR / applications.SELF_ID, {"answers": kept})
    print(f"\nSaved. {len(kept)} answer(s) are filled in from now on.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", help="a role's number on the board, or list, stop, resume, self-id")
    ap.add_argument("num", nargs="?", default="", help="the role's number, for self-id")
    args = ap.parse_args(argv)
    try:
        if args.what == "stop":
            applications.stop()
            print("Stopped. Nothing is filled in or sent until: python -m pipeline.apply_form resume")
        elif args.what == "resume":
            applications.resume()
            print("Switched back on.")
        elif args.what == "list":
            for app in applications.everything():
                print(f"{(app.get('sent_at') or app['history'][-1]['at'])[:10]}  {app['state']:<12} {app['company']}: {app['role']}"
                      + (f"\n    {app['why']}" if app.get("why") else ""))
            print(f"{applications.sent_today()} sent today." + (" Applications are stopped." if applications.stopped() else ""))
        elif args.what == "self-id" and args.num.isdigit():
            return save_self_id(career_ops_dir(), args.num)
        elif args.what.isdigit():
            return apply_to(career_ops_dir(), args.what)
        else:
            ap.error("give a role's number, or list, stop, resume, or self-id and a number")
    except Refused as exc:
        print(exc)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nStopped here. `python -m pipeline.apply_form list` says whether anything was sent.")
        return 1
    return 0


if __name__ == "__main__":
    line_buffer_stdout()

    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    sys.exit(main())
