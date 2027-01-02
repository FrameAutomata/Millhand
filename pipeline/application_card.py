"""What the board shows of one application (pipeline/apply_form.py fills it in and sends
it, pipeline/applications.py keeps it), read from disk and nothing else: no AI, no
fetch, nothing filled in.

- **What is shown is what is sent.** Once the form is filled in, every answer on the
  card is the one the record holds (`apply_form.as_sent`), not the one the person's saved
  answers give today; one that has changed since says so. `shown` is the record's digest,
  and Approve sends it back. Where Auto sends it, nobody has to press anything, and the
  card says when it goes (`auto_apply.outlook`).
- **A picture or a file has its content in its link**, so a page can't show an old one
  beside new answers. Links name the application by its random `ref`, never by the
  employer's posting.
- A role found on two job boards is one application, which belongs to the row it was
  started from. The other row's card says where it is."""
from __future__ import annotations

import contextlib
import hashlib
import re
from pathlib import Path

from pipeline import (applications, apply_form, apply_kit, auto_apply, employer_posting, form_answers, form_runner, handoff, never_apply,
                      notices, search_config)
from pipeline.app import data
from pipeline.applications import APPLIED, APPROVED, BY_AUTO, BY_HAND, CODE, OPEN, READY, SENDING, UNCONFIRMED, Refused
from pipeline.role_select import job_for_row
from pipeline.screen import posting_key

PICTURES = {"filled": "filled.jpg", "sent": "sent.jpg"}
KINDS = (*PICTURES, "resume", "cover")
_REF = re.compile(r"\A[0-9a-f]{16}\Z")
_DONE = (APPLIED, UNCONFIRMED, BY_HAND)

ONLY_YOU = "Only you can answer this. Your answer is used for this application alone."
FROM_KIT = "This comes from the role's apply kit. Build it again there, then start this one again."
OWN_RESUME = "This is your own résumé. To send one made for this role, start again with the apply kit."
FROM_PROFILE = "Your city comes from your profile."
NOT_FILLED = ("In a search box like this the form filler can only put your city, and only when your profile has your "
              "city, state and country. This one is left blank.")


def _names() -> list[str]:
    """Every application, the one that counts for its row last: one that was sent, else
    the last changed. An employer who posts a job again gives its row a second."""
    def key(name: str) -> tuple:
        at = applications.folder(name)
        try:
            return (at / applications.SENT).exists(), (at / applications.RECORD).stat().st_mtime_ns
        except OSError:
            return False, 0
    return sorted(applications.names(), key=key)


def records():
    """Every record that can be read. One that can't is the sender's to stop at, and must
    not take the board down with it."""
    for name in _names():
        with contextlib.suppress(Refused):
            if app := applications.load(name):
                yield app


def by_ref(ref: str) -> dict | None:
    return next((a for a in records() if a.get("ref") == ref), None) if _REF.match(ref) else None


def of_row(career_ops, row: dict) -> dict | None:
    """The application of this row, or of the same job found on another job board."""
    if own := [a for a in records() if apply_form.is_for(a, row)]:
        return own[-1]
    job = job_for_row(row)
    posting = employer_posting.saved(career_ops, job)
    links = [job.url, posting.url if posting and posting.status == employer_posting.CONFIRMED else ""]
    return next((a for link in links if (app_id := apply_form.id_in(link, job.company)) and (a := applications.load(app_id))), None)


def _settled(app: dict) -> dict:
    """The record, with a send that nobody is running any more told as it is."""
    if app["state"] in _DONE or not applications.sent_at(app["id"]):
        return app
    with contextlib.suppress(Refused):           # somebody is: the terminal, say
        with applications.one_at_a_time():
            pass
    return applications.load(app["id"])


def card(career_ops, row: dict, *, busy: bool = False) -> dict:
    """The JSON behind the card. `busy` is whether this board is working on it now."""
    co, job = Path(career_ops), job_for_row(row)
    if job is None:
        raise Refused("This role has no link to a posting.")
    app, elsewhere = of_row(co, row), None
    if app and not busy:
        app = _settled(app)
    if app and not apply_form.is_for(app, row) and not applications.sent_at(app["id"]):
        elsewhere = apply_form.started_elsewhere(apply_form._rows(co), app, row)
        app = None
    out = {"state": "", "why": "", "refused": "", "elsewhere": elsewhere and elsewhere["num"],
           "stopped": applications.stopped(), "sent_today": 0, "per_day": None, "status": row.get("status", ""),
           "score": row.get("score_value"), "area": job.area, "facts": apply_kit._facts(co, job), "ask_first": apply_kit._ask_first(co, job)}
    try:
        rules = apply_form.read_rules()
        out.update(per_day=rules.per_day, hidden_check=rules.hidden_check, sent_today=applications.sent_today())
        if not (app and applications.sent_at(app["id"])) or applications.wanted_a_code(app):
            apply_form._role(rules, row)
            if app and apply_form.on_never_list(app, rules.never):
                raise Refused(never_apply.REFUSAL.format(company=app["about"]["company"]))
            if not app and not _may_know(co, job):
                raise Refused(apply_form.NOT_KNOWN)
    except Refused as exc:
        out["refused"] = str(exc)
    return {**out, **_application(co, row, job, app)} if app else out


def _may_know(co: Path, job) -> bool:
    """Could the form filler know this role's form? No only when it is certain: the
    employer's own posting was found, and neither link is of a system it knows."""
    posting = employer_posting.saved(co, job)
    if not posting or posting.status != employer_posting.CONFIRMED:
        return True
    return bool(apply_form.form_of(co, job))


def _why(app: dict) -> str:
    """What the record says of why it is where it is. Not for one of Auto's that only waits
    for its turn, the day's room or the form filler: it is tried again, and the card says
    what Auto makes of it now."""
    why = app.get("why") or ""
    return "" if app["state"] == READY and app.get("by") == BY_AUTO and apply_form.no_fault(why) else why


def _outlook(co: Path, app: dict, row: dict) -> dict:
    """What Auto makes of it. Nothing when something can't be read, which the card says already."""
    with contextlib.suppress(Refused):
        return auto_apply.outlook(co, app, row)
    return dict(auto_apply.NOTHING)


def _application(co: Path, row: dict, job, app: dict) -> dict:
    state, sent = app["state"], applications.sent_at(app["id"])
    wanted_code = bool(sent) and applications.wanted_a_code(app)
    about = app.get("about") or {}
    if state == OPEN and app.get("form"):
        apply_form.accept_notices(co, app)       # they may have said so since it was read
    out = {"state": state, "why": _why(app), "url": app["url"], "sent_at": sent, "by": app.get("by") or "", "auto": _outlook(co, app, row),
           **{k: about.get(k) or "" for k in ("company", "title", "place")},
           "again": not sent or wanted_code, "wanted_code": wanted_code, "only_self_id": bool(app.get("only_self_id")), "kit": bool(app.get("kit")),
           "asks": [{**a, "agreed": a["text"] in app["agreed"], "usual": bool(a.get("usual"))} for a in app.get("asks") or []],
           "items": [], "files": [], "pictures": {}, "check": app.get("check") not in (None, "off"), "later": False,
           "listed": bool(_tag(app)) and not applications.out_of_reach(app, row) and (state != BY_HAND or _still_theirs(co, row, app, apply_form.applied_to(co, apply_form._rows(co)))),
           "closed": (not sent or wanted_code) and bool(apply_kit._employer(co, job).get("closed")),
           "last": "" if _why(app) else notices.ended(app).get("why", "")}
    if app.get("form"):
        items = apply_form.sort_out(co, job, app)
        unread = _unread(app, items)
        out["items"] = [_item(app, item, item["id"] in unread) for item in items]
        out["waiting"] = bool(apply_form.unanswered(app, items))
        out["outdated"] = state in (OPEN, READY) and out["kit"] and apply_form.outdated(co, row, job, app)
        which = [a["file"] for a in app["answers"].values() if "file" in a] if state not in (OPEN, BY_HAND) else (
            [i["answer"] for i in items if i["kind"] == "file" and i["answer"]])
        out["files"] = [{**_file(app, w), "unread": any(i["answer"] == w and i["id"] in unread for i in items if i["kind"] == "file")} for w in which]
    if state in (APPROVED, CODE):                # a terminal may be sending it
        out["held"] = applications.held_elsewhere()
    if state == CODE:
        out["code"] = app["code"]
    out.update(parked=state == OPEN and bool(app.get("parked")), own_resume=bool(app.get("auto")) and not app.get("with_ai"))
    if state in (READY, APPROVED):
        out.update(shown=applications.digest(app), later=bool(app.get("later")))
    for kind in ("filled",) if state in (READY, APPROVED) else PICTURES if sent else ():
        if made := _picture(app, kind):
            out["pictures"][kind] = made
    return out


def _unread(app: dict, items: list[dict]) -> set[str]:
    """The questions of one that may go by itself whose answer or file an AI wrote and the
    person hasn't read, for the card to mark. Any other waits for them to read it anyway."""
    if not app.get("with_ai"):
        return set()
    if app["state"] != OPEN:
        return set(applications.unread(app))
    return {i["id"] for i in items if i["unread"]}


def _item(app: dict, item: dict, unread: bool = False) -> dict:
    out = {k: item[k] for k in ("id", "label", "hint", "after", "note", "kind", "options", "required", "max", "self_id",
                                "status", "state", "answer", "basis", "source", "near")}
    if item["self_id"]:
        out["note"] = ""
    elif item["status"] == form_answers.YOURS and item["state"] != apply_form.STOPS:
        out["note"] = ONLY_YOU
    if item["kind"] == "file":
        made = (app["files"].get(item["answer"]) or {}).get("ai", bool(app.get("with_ai")))
        out["fixed"] = FROM_KIT if made or not app.get("auto") else OWN_RESUME
    else:
        out["fixed"] = "" if not item["lookup"] else FROM_PROFILE if item.get("city") else NOT_FILLED
    out.update(changed=False, unread=unread)
    if app["state"] not in (OPEN, READY):        # nothing to change there now, and today's answers aren't what was sent
        out.update(source="", near=None)
    if app["state"] in (OPEN, BY_HAND) and not app.get("sent_at"):
        if out["fixed"] and item["answer"]:
            out["shown"] = app["files"][item["answer"]]["name"] if item["kind"] == "file" else item["city"]["find"]
        return out
    now = apply_form._for_runner(item) if item["state"] == apply_form.FILLED else None
    out.update(shown=apply_form.as_sent(app, item) or "",
               changed=app["state"] == READY and now != app["answers"].get(item["id"]),
               state=apply_form.FILLED if item["id"] in app["answers"] else apply_form.BLANK)
    return out


def _version(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()[:12]


def _link(app: dict, kind: str, content: bytes) -> str:
    return f"/api/application/file/{app['ref']}/{kind}?v={_version(content)}"


def _picture(app: dict, kind: str) -> str:
    try:
        return _link(app, kind, (applications.folder(app["id"]) / PICTURES[kind]).read_bytes())
    except OSError:
        return ""


def _file(app: dict, which: str) -> dict:
    kept = app["files"][which]
    content = (applications.folder(app["id"]) / kept["path"]).read_bytes()
    return {"which": which, "label": kept["label"], "name": kept["name"], "note": kept["note"], "url": _link(app, which, content),
            "text": content.decode("utf-8", "replace") if which == "cover" else ""}


def file(ref: str, kind: str, version: str) -> tuple[bytes, str, str] | None:
    """(content, media type, name) of what one of the card's links names, or None when it
    is not there or no longer what the link was made for."""
    app = by_ref(ref) if kind in KINDS else None
    if app is None:
        return None
    kept = {"path": PICTURES[kind], "type": "image/jpeg", "name": PICTURES[kind]} if kind in PICTURES else app["files"].get(kind)
    if not kept:
        return None
    try:
        content = (applications.folder(app["id"]) / kept["path"]).read_bytes()
    except OSError:
        return None
    return (content, kept["type"], kept["name"]) if version == _version(content) else None


# ── the board's list ─────────────────────────────────────────────────────────

NOT_SENT = "not sent"
_summaries: dict[Path, tuple] = {}               # the board asks for every record on every load


def _tag(app: dict) -> str:
    """What the list says of it. One the form filler had to leave to the person stays on it
    from when its kit was first built, until they move the role on (or `_still_theirs`).
    One with no place to wait yet (packets.py) is a packet and nothing else."""
    if app["state"] == OPEN and app.get("parked"):
        return ""
    if app["state"] == BY_HAND:
        return BY_HAND if (app.get("kit") or app.get("listed")) and app.get("why") != form_runner.WHY["closed"] else ""
    return "" if app["state"] == APPLIED else NOT_SENT if app["state"] == READY and _why(app) else app["state"]


def _still_theirs(co: Path, row: dict, app: dict, applied: list) -> bool:
    """Is one left to the person still to be done? Not once they have applied to the job
    from another row, the employer has closed it, or they never apply to the employer
    whose form it turned out to be."""
    job = job_for_row(row)
    return not (apply_form.on_never_list(app, never_apply.listed(root=search_config.ROOT))
                or apply_form.among(applied, job, app) or apply_kit._employer(co, job).get("closed"))


def _summary(path: Path) -> tuple | None:
    """(whose row, what the list says of it, its name in a link, the title it was sent for
    or "", whether it leaves the list when its row has an area: `applications.out_of_reach`) for one
    record."""
    try:
        at = path.stat()
        stamp = (at.st_mtime_ns, at.st_size)
        if (kept := _summaries.get(path)) and kept[0] == stamp:
            return kept[1]
        app = applications.load(path.parent.name)
        got = ((app["company"], app["role"], posting_key(app["found"])), _tag(app), app["ref"],
               handoff.role_key(app["company"], app["role"]) if app["state"] in (APPLIED, UNCONFIRMED) else "",
               applications.out_of_reach(app, {"area": "?"}))
    except (OSError, Refused, KeyError):
        return None
    _summaries[path] = (stamp, got)
    return got


def flag(career_ops, rows: list[dict], working=lambda row: False) -> None:
    """Set `application` on each row still waiting for one: open, ready, not sent (it was
    approved, and something kept it), approved, sending, code, unconfirmed, by hand, or "". `working`
    says whether this board is filling in or sending a row's. And, whatever the row's
    status, `application_ref`, by which a message's link finds it. `application_goes` is on
    a ready one that Auto sends, where the others wait for the person's yes. `sent_already`
    is on a row that looks like the same job as one sent from another row."""
    co, tags, sent, applied = Path(career_ops), {}, set(), None
    settings = {"on": False}
    with contextlib.suppress(Refused):           # Auto's panel says so when they can't be read
        settings = applications.auto()
    for name in _names():
        if got := _summary(applications.folder(name) / applications.RECORD):
            whose, tag, ref, title, leaves = got
            tags[whose] = name, tag, ref, leaves
            sent |= {name, title} if title else set()
    for row in rows:
        row["application"] = row["application_ref"] = ""
        row["sent_already"] = row["application_goes"] = False
        if not tags:
            continue
        name, tag, row["application_ref"], leaves = tags.get(
            (row["company"], row["role"], posting_key(data.extract_url(row["notes"]))), ("", "", "", False))
        if leaves and row.get("area"):
            tag = ""
        if row.get("status_canonical") == "Evaluated":
            if tag in (APPROVED, SENDING, CODE) and not working(row) and not applications.held_elsewhere():
                tag = BY_HAND if tag == CODE else _dropped(name)
            if tag == BY_HAND:
                applied = apply_form.applied_to(co, rows) if applied is None else applied
                with contextlib.suppress(Refused):
                    tag = BY_HAND if _still_theirs(co, row, applications.load(name), applied) else ""
            row["application"] = tag
            row["application_goes"] = tag == READY and _goes(co, name, rows, settings)
            row["sent_already"] = bool(sent) and not name and _was_sent(row, sent)


def _goes(co: Path, name: str, rows: list[dict], settings: dict) -> bool:
    """Does Auto send this one? The list is read all the time, so it is never what fails."""
    try:
        with apply_form.one_reading({co: rows}):
            return settings["on"] and auto_apply.will_go(co, applications.load(name), settings)
    except Exception:                            # noqa: BLE001
        return False


def _was_sent(row: dict, sent: set[str]) -> bool:
    """Is this job, or this title at this employer, one of those `sent`? By its link and its
    title alone, as this is asked of every row each time the board is opened: a role found
    on a job board under another title isn't known here, though nothing is sent for it."""
    return (apply_form.id_in(data.extract_url(row["notes"]), row["company"]) in sent
            or handoff.role_key(row["company"], row["role"]) in sent)


def _dropped(name: str) -> str:
    """What to call one that nobody is sending any more: the board was restarted, say."""
    try:
        return UNCONFIRMED if applications.sent_at(name) else NOT_SENT
    except Refused:
        return UNCONFIRMED
