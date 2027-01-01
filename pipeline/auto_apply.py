"""Auto: which applications go out without a tap, and when.

Off until the person switches it on (`applications.set_auto`). It is a second kind of yes
beside their own, given to an application that needs nothing from them, and nothing else
about sending changes: pipeline/apply_form.py puts it to every rule it puts theirs to, and
`applications.begin` still sends each one once.

The daily run (pipeline/packets.py) gets such a one ready with the person's own résumé, so
nothing in it was written by an AI but answers they approved, and stamps it. Once they have
ticked `ai_writing`, what an AI wrote may be in it too, checked by a second AI call
(pipeline/ai_check.py), and it says so wherever it is shown. The board's server sends it. `refuse` is the one test, asked when one is picked (`next_one`), when it is
given its yes (`say_yes`) and when it is filled in and about to go (`apply_form.send`'s
`last_look`). It never counts the yes it is asked about.

- `why_not` is about the application: it says why this one waits for the person.
- `halted` holds up all of them: the switch, the limits, or something that went wrong.
- `goes_at` is the clock: the time the person is given to look first, and the hours. The
  server also leaves one alone for as long as `LOOKING` after its card was opened.

No AI and no network but the message that one is about to go (`say_holds`)."""
from __future__ import annotations

import json
import re
from datetime import datetime, time, timedelta
from functools import lru_cache
from pathlib import Path

from pipeline import (applications, apply_form, apply_kit, career_ops_map, employer_posting, form_runner, notices, places, search_config,
                      wordings)
from pipeline._batch_common import closed_by_recheck, parse_machine_summary
from pipeline.applications import APPLIED, APPROVED, BY_AUTO, CODE, OPEN, PAUSED, READY, SENDING, UNCONFIRMED, Refused
from pipeline.remote_signal import search_passes
from pipeline.work_location import MODE_REMOTE, work_location_from_notes

OFF = "It is switched off."
NOT_TAKEN = "Discord hasn't taken the message about it yet, and it waits for that."
TOLD_FIRST = "You are sent a message about it first."
WAITED = "It was ready before you last changed whether AI writing may go."
CHANGED = "Something has changed since it was filled in, so the daily run fills it in again first."
OTHERS_FIRST = "Others go first, and there is no room for this one yet."
TRIED = "It was tried and didn't go today. It is tried once more tomorrow."
_FOR_NOW = (CHANGED, TRIED)      # the daily run fills it in again, or the day passes, and then it may go
NOTHING = {"goes": "", "why": "", "later": False}
GOES = "An application goes by itself {when}. Open it to look it over, or to keep it back."
FAILURES = 3                     # in a row, in a day: something is wrong, and the next would fail too
FILLER_REST = timedelta(hours=1)
SAY_AGAIN = timedelta(hours=1)
LOOKING = timedelta(minutes=10)  # one whose card was just opened is left alone: they may be about to change it
_no_code = (form_runner.WHY["code"], form_runner.WHY["no_code"], applications.CUT_OFF_WAITING)
_not_taken: datetime | None = None               # when Discord last refused a message of `say_holds`


def _yeses(app: dict) -> list[tuple[dict, dict]]:
    """(each yes Auto gave it, how that ended: {} while it is being acted on), oldest first."""
    history = app.get("history") or []
    return [(was, next((then for then in history[i + 1:] if then["state"] not in (SENDING, CODE)), {}))
            for i, was in enumerate(history) if was["state"] == APPROVED and was.get("by") == BY_AUTO]


def _day(settings: dict) -> int:
    """The most in a day: Auto's own limit or the search config's, whichever is lower."""
    return min(settings["per_day"], apply_form.read_rules().per_day)


def _room(settings: dict) -> int:
    """How many more may go today, by the day's limit and the week's."""
    return max(0, min(_day(settings) - applications.sent_today(), settings["per_week"] - applications.sent_in(7)))


def halted(settings: dict, *, full: bool = True) -> str:
    """Why none of Auto's may go now, or "". Refused when a record can't be read: it may be
    of one that was sent. `full=False` leaves out the day's limit, for a message about one
    that goes on another day."""
    if applications.stopped():
        return "Applications are stopped."
    if full and (n := applications.sent_today()) >= (most := _day(settings)):
        return f"{n} went today, and the most in a day is {most}."
    if (n := applications.sent_in(7)) >= settings["per_week"]:
        return f"{n} went in the last 7 days, and the most is {settings['per_week']}."
    now = applications._now()
    ends = sorted((end for app in applications.everything() for _, end in _yeses(app) if end), key=lambda end: end["at"])
    today = [end for end in ends if end["at"][:10] == now.date().isoformat()]
    if any(end["why"].startswith(_no_code) for end in today):
        return "An employer's site emailed you a code today, and it wasn't entered. It goes on tomorrow."
    told = [end for end in today if end["state"] == APPLIED or not apply_form.no_fault(end["why"]) or apply_form.filler_down(end["why"])]
    if len(told) >= FAILURES and all(end["state"] != APPLIED for end in told[-FAILURES:]):
        return f"The last {FAILURES} didn't go as they should. It goes on tomorrow."
    if any(apply_form.filler_down(end["why"]) and now - datetime.fromisoformat(end["at"]) < FILLER_REST for end in ends):
        return "The form filler isn't working. It tries again within the hour."
    return ""


_REMOTE_DASH = re.compile(r"(?<=\bremote)-(?!friendly\b)|-(?=remote\b)", re.I)      # "US-Remote"


@lru_cache(maxsize=4)
def _areas(passes: str) -> list:
    return career_ops_map.areas(json.loads(passes))


# Towns that need no state beside them. Places.tsv.gz has every US and Canadian village, so any
# other name it has there alone may be a word or a place abroad: "Friendly", "North", "Yorkshire".
_WELL_KNOWN = {
    **dict.fromkeys("""atlanta,austin,baltimore,boston,chicago,cincinnati,dallas,denver,detroit,fort worth,honolulu,houston,indianapolis,\
kansas city,las vegas,los angeles,miami,milwaukee,minneapolis,nashville,new orleans,new york city,oklahoma city,omaha,philadelphia,\
phoenix,pittsburgh,sacramento,salt lake city,san antonio,san diego,san francisco,seattle,tampa,tucson""".split(","), "US"),
    **dict.fromkeys("calgary,edmonton,montreal,ottawa,winnipeg".split(","), "CA")}


def _places(text: str):
    """Each place it names, in its parts. A country alone says where those beside it are:
    "Remote - US (Ohio)" is one place, and so is "UK - North"."""
    for one in re.split(r"[;|\u2022\n]", _REMOTE_DASH.sub(" - ", text)):
        spots = wordings._spots(one)
        lands = [s for s in spots if len(s) == 1 and places.country_code(s[0]) and s[0].lower() not in _regions()]
        yield from [s + lands[0] for s in spots if s != lands[0]] if len(lands) == 1 and len(spots) > 1 else spots


def _regions() -> dict:
    return {**places._country("CA").regions, **places._country("US").regions}


def _is_home(parts: list[str], codes: set, states: set | None) -> bool | None:
    """Is this one place ("Austin", "TX") in a country the person searches? None when that
    isn't certain: "London" may be in several countries, and "Chicago" is only in one. With
    `states`, the ones they search, a state alone that isn't one of them isn't certain
    either: "Remote, Ohio" may be for people living there."""
    code, names = wordings._country_of_one(parts), [p.lower() for p in parts]
    regions = _regions()
    said = [n for n in names if n in regions]
    if code is None and len(names) == 1 and not said and not places.country_code(names[0]):
        found = set(wordings._towns().get(names[0], ()))
        code = _WELL_KNOWN.get(names[0]) or (next(iter(found)) if len(found) == 1 and not found & {"US", "CA"} else None)
    if code is None:
        return None
    if states is not None and said and all(n in said or places.country_code(n) for n in names):
        town = any(at[0] == regions[said[-1]] for n in said[:-1] for at in places._country(code).towns.get(n, ()))    # "New York, NY"
        if not town and not states & {regions[n] for n in said}:
            return None
    return code in codes


def unsure_of_place(app: dict, row: dict) -> str:
    """Why it isn't certain that the person can work where this job is, or "". `area` on a
    row is only set when it is certain that they can't, which is right for the order of a
    list and not for applying without them. The form and the evaluation may each name places.
    A remote job will do when one of each is certainly in a country they search, or none is
    named; any other has to name one, and that same one has to be in reach of a search."""
    at, place = work_location_from_notes(row.get("notes")), (app.get("about") or {}).get("place") or ""
    areas = _areas(json.dumps(search_passes(search_config.load_search_config(root=search_config.ROOT)), default=str))
    named = [p for p in (place, ", ".join(filter(None, (at.metro, at.state if at.state not in at.metro else "")))) if p]
    remote, codes = at.mode == MODE_REMOTE, {a.code for a in areas}
    states = {a.centre.region for a in areas} if remote else None
    home = [[(_is_home(parts, codes, states), parts) for parts in _places(p)] for p in named]
    if remote:
        sure = all(not each or any(h for h, _ in each) for each in home)
    else:
        near = [a for a in areas if not (at.mode and a.remote)]          # a remote search is no reason to go to an office
        reach = [[h for h, parts in each if h is not False and employer_posting.in_reach(
            ("Remote " if re.search(r"\bremote\b", p, re.I) else "") + ", ".join(parts), near)] for p, each in zip(named, home)]
        sure = all(reach) and any(True in each for each in reach) and all(employer_posting.in_reach(p, near) for p in named)
    return "" if sure else f"It isn't clear that you can work where it is: {'; '.join(named) or 'it names no place'}."


def doubts(career_ops, row: dict) -> str:
    """What the role's own evaluation leaves to the person, or "". Its decision is held back
    for a place or a requirement while the score stays as it is, so the score doesn't say it."""
    job = apply_form.job_for_row(row)
    facts = apply_kit._facts(Path(career_ops), job)
    if facts["blocker"]:
        return f"Its evaluation names something that may rule it out: {facts['concern']}"
    if not facts["decision"]:
        return "Its evaluation isn't on this board, or doesn't say whether to apply."
    summary = parse_machine_summary(report := apply_kit._report(Path(career_ops), job))
    if summary.get("hard_stops", "missing"):     # one that isn't valid YAML comes back with its decision alone
        return "It can't be read in its evaluation whether anything rules it out."
    if "suspicious" in str(summary.get("legitimacy_tier") or re.findall(r"^\W*Legitimacy\W.*", report, re.M)).lower():
        return "Its evaluation finds the posting suspicious."
    return "" if facts["decision"].lower() == "apply" else f"Its evaluation says “{facts['decision']}”, not “Apply”."


def unfit(career_ops, app: dict, row: dict, settings: dict) -> str:
    """Why the role itself is one for the person to decide on, or ""."""
    if row.get("skip_decided"):
        return "Its evaluation says to skip this role."
    if row.get("area"):
        return f"It is outside the places you search: {row['area']}."
    from pipeline import packets                 # which imports this module
    line = max(settings["min_score"], packets._saved().get("min_score", 0))     # nothing under that is got ready
    if (score := row.get("score_value")) is None or score < line:
        return f"Its score is under {line}."
    return doubts(career_ops, row) or unsure_of_place(app, row)


def why_not(career_ops, app: dict, row: dict, settings: dict) -> str:
    """Why this one, filled in, waits for the person's own yes, or "". By today's rules,
    answers and files, and nothing is changed."""
    if (why := _not_for_auto(career_ops, app, row, settings)) and why != TRIED:
        return why
    try:
        barred, left, changed = apply_form.look_again(career_ops, row, app)
    except Refused as exc:
        return str(exc)
    return barred or left or (CHANGED if changed else why)


def will_go(career_ops, app: dict, settings: dict) -> bool:
    """Does this one, filled in, go by itself, be it only once what holds them all up is over?
    Refused when the board no longer has one row for it."""
    row = apply_form._on_board(apply_form._rows(Path(career_ops)), app)
    return settings["on"] and not applications.stopped() and why_not(career_ops, app, row, settings) in ("", *_FOR_NOW)


def may_take(app: dict, settings: dict) -> bool:
    """One the daily run got ready for the person, who hasn't taken it in hand: with AI writing
    allowed to go unread it may go by itself too, where that was all it waited for."""
    return (settings["on"] and settings["ai_writing"] and app["state"] == OPEN and bool(app["kit"]) and not app.get("auto")
            and not app.get("theirs", True) and not app.get("yours") and not app.get("tries"))


def _not_for_auto(career_ops, app: dict, row: dict, settings: dict) -> str:
    """The part of `why_not` that holds for one that isn't filled in yet as well."""
    if app.get("yours"):
        return "You kept this one for yourself."
    if any(other.get("yours") and other["id"] != app["id"] and apply_form.same_job(other, app) for other in applications.everything()):
        return "You kept another application for this job for yourself."
    if not app.get("auto") or app.get("tries"):
        return "It wasn't got ready to go by itself."
    if app["auto"] != settings["since"]:
        return "It was got ready before Auto was last switched on."
    if (yes := [was for was in app["history"] if was["state"] == APPROVED]) and not yes[-1].get("by"):
        return "You approved this one yourself, and it didn't go."
    waited = applications.waited(app, settings)
    if applications.unread(app) and (waited or not (settings["ai_writing"] and app.get("with_ai") == settings["ai_since"])):
        return applications.UNREAD
    if waited:
        return WAITED
    today = applications._now().date().isoformat()
    tried = [end["at"][:10] for _, end in _yeses(app) if end and end["state"] != APPLIED and not apply_form.no_fault(end["why"])]
    if len(tried) > 1:
        return "It was tried and didn't go, more than once."
    if any(other["num"] != row["num"]
           and (other["status_canonical"] == "SKIP" or other["status_canonical"] == "Discarded" and not closed_by_recheck(other["notes"]))
           and (apply_form.same_job(other, app) or (its := apply_form.job_for_row(other))
                and app["id"] in [apply_form.id_in(link, its.company) for link in apply_form._links(career_ops, its)])
           for other in apply_form._rows(Path(career_ops))):
        return "You skipped this job on another row of your board."
    if why := unfit(career_ops, app, row, settings):
        return why
    try:
        job = apply_form._role(apply_form.read_rules(), row)
    except Refused as exc:
        return str(exc)
    if apply_kit._employer(Path(career_ops), job).get("closed"):
        return "The posting has closed."
    return TRIED if today in tried else ""       # last, since what is above it lasts longer than a day


def _opening(at: datetime, hours: list[int]) -> datetime:
    """`at`, or the next time after it that is within the hours, by this computer's clock."""
    at = at.astimezone()
    if hours[0] <= at.hour < hours[1]:
        return at
    day = at.date() + timedelta(days=at.hour >= hours[1])
    return datetime.combine(day, time(hours[0])).astimezone()


def _ready_at(app: dict) -> str:
    return next(was["at"] for was in reversed(app["history"]) if was["state"] == READY)


def _said_at(app: dict) -> datetime | None:
    """When Discord took the message that this one goes by itself, as it is filled in now."""
    said = applications.told(app["id"]).split("\n")[0].split(" ")
    return datetime.fromisoformat(said[2]) if said[:2] == [notices.GOES.strip(), _ready_at(app)] else None


def _tells(settings: dict) -> bool:
    return bool(settings["hold_minutes"]) and notices.set_up()


def goes_at(app: dict, settings: dict, now: datetime | None = None) -> datetime | None:
    """When its time to be looked at is over, and within the hours: now at the earliest.
    None until the person has been sent word of it, where they are."""
    now = now or applications._now()
    start = _said_at(app) if _tells(settings) else datetime.fromisoformat(_ready_at(app))
    return start and _opening(max(now, start + timedelta(minutes=settings["hold_minutes"])), settings["hours"])


def _when(at: datetime, now: datetime) -> str:
    return ("" if at.date() == now.astimezone().date() else f"on {at:%A} {at.day} {at:%B} ") + f"at about {at:%H:%M}"


def refuse(career_ops, app: dict, settings: dict | None = None) -> None:
    """Raise unless this one may go by itself, now. What holds up all of them starts with
    `applications.PAUSED`, and isn't held against this one."""
    settings, now = settings or applications.auto(), applications._now()
    if not settings["on"]:
        raise Refused(PAUSED + OFF)
    if why := halted(settings):
        raise Refused(PAUSED + why)
    if why := why_not(career_ops, app, apply_form._on_board(apply_form._rows(Path(career_ops)), app), settings):
        raise Refused(f"It didn't go by itself. {why}")
    at = goes_at(app, settings, now)
    if at is None or at > now:
        raise Refused(PAUSED + (f"It goes {_when(at, now)}." if at else NOT_TAKEN))


def in_line(career_ops, settings: dict, now: datetime) -> tuple[list[tuple[dict, datetime | None]], str]:
    """(each application that may go by itself with its `goes_at`, best score first and
    then the one ready longest, what went wrong with looking at one: its kind, and no
    names). One bad record keeps no other back, but Refused when one can't be read."""
    going, wrong = [], ""
    with apply_form.one_reading():
        rows = apply_form._rows(Path(career_ops))
        for app in applications.everything():
            if app["state"] != READY:
                continue
            try:
                row = apply_form._on_board(rows, app)
                if not why_not(career_ops, app, row, settings):
                    going.append((-row["score_value"], _ready_at(app), app["id"], app, goes_at(app, settings, now)))
            except Refused:                      # it has no row any more
                continue
            except Exception as exc:             # noqa: BLE001 - its text could name the employer
                wrong = type(exc).__name__
                print(f"[auto] one application couldn't be looked at ({wrong})")
    return [(app, at) for *_, app, at in sorted(going, key=lambda each: each[:3])], wrong


def next_one(career_ops, settings: dict, skip=()) -> tuple[dict | None, str]:
    """(the application that goes now, or None, what went wrong with looking at one, or "").
    `skip` are the ids of those to leave alone: one the person has open, say."""
    if not settings["on"] or halted(settings):
        return None, ""
    going, wrong = in_line(career_ops, settings, now := applications._now())
    return next((app for app, at in going if at and at <= now and app["id"] not in skip), None), wrong


def say_yes(career_ops, app_id: str) -> dict:
    """Give one its yes, if it may still go. It is then sent with
    `apply_form.send(..., last_look=auto_apply.refuse)`."""
    with applications.changing:
        app = applications.load(app_id)
        if app is None or app["state"] != READY:
            raise Refused("It isn't waiting to go any more.")
        refuse(career_ops, app)
        return applications.approve(app, applications.digest(app), by=BY_AUTO)


def say_holds(career_ops, settings: dict, *, urlopen=None) -> str:
    """Tell the person of each one that goes by itself, for as many as may go today and
    this week, and return what kept that from working, or "". Its time to be looked at
    starts once Discord has the message. Only within the hours: nobody is woken by it. A few
    at each look, as Discord takes about five at once and turns the rest away."""
    global _not_taken
    now = applications._now()
    if not settings["on"] or not _tells(settings) or halted(settings, full=False) or _opening(now, settings["hours"]) > now:
        return ""
    if _not_taken and now - _not_taken < SAY_AGAIN:
        return NOT_TAKEN
    _not_taken = None
    going, _ = in_line(career_ops, settings, now)
    at = _opening(now + timedelta(minutes=settings["hold_minutes"]), settings["hours"])
    due = [then.date() for _, then in going if then]     # told of already: each takes a place on the day it goes
    room = min(_day(settings) - due.count(at.date()) - (applications.sent_today() if at.date() == now.astimezone().date() else 0),
               settings["per_week"] - applications.sent_in(7) - len(due))
    for app in [app for app, then in going if then is None][:max(0, min(room, 4))]:
        what = f"{notices.GOES}{_ready_at(app)} {now.isoformat(timespec='seconds')}\n{notices.last_said(app)}"
        text = GOES.format(when=_when(at, now)) + (f" {applications.UNREAD}" if applications.unread(app) else "")
        if not notices.tell(app["id"], what, text, app["ref"], urlopen=urlopen):
            _not_taken = now
            return NOT_TAKEN
    return ""


def outlook(career_ops, app: dict, row: dict, settings: dict | None = None) -> dict:
    """What the card, which is being opened now, says of this one: `goes`, when it goes by
    itself ("" when that isn't known), `why` it doesn't, and `later`, whether it still does
    once that is over, or once an open one is filled in, by the `daily` run where that is
    there. All blank while Auto is off."""
    out, settings = dict(NOTHING), settings or applications.auto()
    if not settings["on"] or app["state"] not in (OPEN, READY):
        return out
    if app["state"] == OPEN:
        daily = may_take(app, settings)
        why = _not_for_auto(career_ops, {**app, "auto": settings["since"]} if daily else app, row, settings)
        later = not applications.stopped() and why in ("", *_FOR_NOW)
        return {**out, "later": later, **({"daily": True} if later and daily else {})}
    try:
        apply_form._on_board(apply_form._rows(Path(career_ops)), app)
    except Refused as exc:                       # two rows for it, so it is never sent
        return {**out, "why": str(exc)}
    if why := why_not(career_ops, app, row, settings):
        return {**out, "why": why, "later": why in _FOR_NOW}
    if why := halted(settings):                  # switched back on, what was ready before is no longer Auto's
        return {**out, "why": why, "later": not applications.stopped()}
    going, _ = in_line(career_ops, settings, now := applications._now())
    going.sort(key=lambda each: each[1] is None)     # those the person has been told of go first
    if app["id"] not in [ahead["id"] for ahead, _ in going][:_room(settings)]:
        return {**out, "why": OTHERS_FIRST, "later": True}
    if at := goes_at(app, settings, now + LOOKING):
        return {**out, "goes": at.isoformat(timespec="seconds")}
    return {**out, "why": NOT_TAKEN if _not_taken else TOLD_FIRST, "later": True}


def page(career_ops) -> dict:
    """What the board's panel shows: the settings, the limits and how much of each is used,
    how many go by themselves, what holds all of them up, and what Auto sent in the last 7
    days. When something can't be read, that is what holds them up, and what isn't known is
    None: Auto can still be switched off. Refused only when its own settings can't be read."""
    settings, now = applications.auto(), applications._now()
    out = {"settings": {name: value for name, value in settings.items() if name not in applications.STAMPS}, "clock": f"{now:%H:%M}", "halted": "",
           "goes": [], "today": None, "week": None, "day_limit": None, "hidden_check": None, "listed": None, "going": None, "sent": [],
           "unread": None}
    try:
        rules = apply_form.read_rules()
        out.update(hidden_check=rules.hidden_check, day_limit=_day(settings), today=applications.sent_today(), week=applications.sent_in(7),
                   listed=[name for name in rules.never if name not in settings["never"]])
        first = (now.date() - timedelta(days=6)).isoformat()
        sent = [app for app in applications.everything()
                if app.get("by") == BY_AUTO and app["state"] in (APPLIED, UNCONFIRMED) and app["sent_at"] >= first]
        out["sent"] = [{**{k: app[k] for k in ("company", "role", "ref", "state")}, "at": app["sent_at"], "ai": bool(applications.unread(app))}
                       for app in sorted(sent, key=lambda app: app["sent_at"], reverse=True)]
        out.update(unread=sum(app["state"] == READY and bool(app.get("with_ai")) and not app.get("yours") and bool(applications.unread(app))
                              and not (settings["ai_writing"] and app["with_ai"] == settings["ai_since"])
                              for app in applications.everything()))
        if settings["on"]:
            going = [] if applications.stopped() else in_line(career_ops, settings, now)[0]
            out.update(halted=halted(settings), going=len(going), goes=[{k: app[k] for k in ("company", "role", "ref")} for app, _ in going])
    except Refused as exc:
        out["halted"] = str(exc)
    return out
