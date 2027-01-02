"""The person's usual answers: what form after form asks, said once and used on every
form that asks it (pipeline/wordings.py decides which questions those are).

- **Only what they said counts.** What setup or the profile says is put in the box for
  them to save (`suggested`), and answers nothing until they do.
- **One that no longer holds stops counting**: whether they may work somewhere, or what
  they ask for, when they have moved to another country.
- They are kept in output/applications/, which is never part of an AI prompt and which
  the start-over reset leaves alone. What the person says of themselves (gender, race,
  a disability) is not here: pipeline/apply_form.py keeps that, and it alone."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from pipeline import applications, handoff, offices, places, wordings
from pipeline._batch_common import read_text
from pipeline.applications import Refused

FILE = "usual-answers.json"
LINE_CHARS, LONG_CHARS = 200, 2000


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: str = "text"           # text, long, tick or choice
    choices: tuple = ()          # (value, what the person reads)
    need: bool = True


@dataclass(frozen=True)
class Fact:
    id: str
    ask: str
    note: str
    fields: tuple[Field, ...]


_MILES = tuple((str(n), f"{n} miles ({km} km)") for n, km in ((10, 15), (20, 30), (30, 50), (40, 65), (50, 80), (75, 120)))
_DAYS = (*((str(n), f"Up to {n} day{'s' if n > 1 else ''}") for n in (1, 2, 3, 4)), ("5", "All five"))
_WEEKS = tuple((str(n), f"{n} week{'s' if n > 1 else ''}") for n in (1, 2, 3, 4, 6, 8, 12))
FACTS = (
    Fact("home", "Where do you live?", "Forms ask for all of it, for your state alone, or whether you live in a country.", (
        Field("street", "Street address", need=False), Field("city", "City"), Field("state", "State or province", need=False),
        Field("zip", "ZIP or postal code", need=False), Field("country", "Country"),
        Field("zone", "Time zone", "choice", tuple((z, z) for z in wordings.ZONES), need=False))),
    Fact("work", "Can you work in {country}?", "", (
        Field("status", "", "choice", (
            (wordings.ANY, "Yes, for any employer, and I will never need one to sponsor me"),
            (wordings.LATER, "Yes for now, but I will need sponsorship later"),
            (wordings.NEEDS, "No, I need an employer to sponsor me"))),)),
    Fact("move", "Would you move for a job?", "", (
        Field("status", "", "choice", (("no", "No, I'd work from where I live"), ("yes", "Yes, anywhere in {country}"))),)),
    Fact("office", "Could you work in an office near where you live?",
         "Forms are told Yes only when the office is clearly within this distance and they ask for no more days than this. It is "
         "measured in a straight line from the middle of your town to the middle of the office's. Any other office is asked about.", (
             Field("miles", "How far from home", "choice", _MILES), Field("days", "Days a week, whichever they are", "choice", _DAYS))),
    Fact("before", "Have you worked for the company you are applying to?",
         "Forms are told No unless your résumé or this list names the company. So list every employer your résumé leaves "
         "out, and any other name yours go by: a short form, an old name, a parent or sister company, or a company you "
         "worked at through an agency.", (
             Field("also", "Other companies and names", "long", need=False),
             Field("all", "With these, my résumé names every company I have worked for", "tick"))),
    Fact("now", "Where do you work, or where did you last work?", "", (
        Field("employer", "Employer"), Field("title", "Job title"), Field("still", "I work there now", "tick", need=False),
        Field("notice", "Notice you have to give there", "choice", (("0", "None"), *_WEEKS), need=False))),
    Fact("pay", "What pay do you ask for?", "Write it the way a form should get it, such as $90,000 to $110,000 a year. "
         "Outside the US, say which dollars, such as CAD 95,000.", (
        Field("text", "Pay"),
        Field("open", "Say “Negotiable” instead, unless the form asks for a number", "tick", need=False),
        Field("year", "One amount for a year, such as 95000, for forms that take only a number", need=False))),
    Fact("start", "How soon after an offer can you start?", "", (
        Field("weeks", "", "choice", (("0", "Right away"), *_WEEKS)),)),
    Fact("bound", "Does any agreement with an employer, now or past, still bind you?",
         "Forms ask whether a non-compete, a non-solicitation agreement or anything like it would limit your work for them. Read what "
         "you signed first, with a staffing agency too: a No is a statement the employer may rely on. Choose “Only confidentiality” if "
         "none of them is a non-compete or a non-solicitation agreement, and none limits where you can work.", (
             Field("status", "", "choice", (
                 (wordings.FREE, "No, none"), (wordings.SOME, "Only confidentiality or the like"),
                 (wordings.TIED, "Yes, or I'm not sure: ask me"))),)),
    Fact("family", "Does a relative or your partner work for a company you might apply to?",
         "Or did one before? Forms are told No unless this list names the company.", (
             Field("also", "Companies where one of them works, or has worked", "long", need=False),
             Field("all", "That is every one I know of", "tick"))),
    Fact("check", "Would you agree to a background check?", "Only whether you'd agree to one. A form that has you sign for the check "
         "itself is still shown to you.", (Field("status", "", "choice", (
             ("drug", "Yes, and to a drug test"), ("check", "Yes, but ask me about a drug test"))),)),
    Fact("record", "May your interviews be recorded?", "Some employers record them for their own notes, and ask first. Anything more, "
         "such as using them for training, is still shown to you.", (Field("status", "", "choice", (("yes", "Yes"), ("no", "No"))),)),
    Fact("texts", "May employers text you about an application?", "By SMS or WhatsApp, at the phone number you gave them.", (
        Field("status", "", "choice", (("yes", "Yes"), ("no", "No"))),)),
    Fact("adult", "Are you 18 or older?", "", (Field("yes", "Yes, I am", "tick"),)),
    Fact("privacy", "May forms be told that you accept the employer's privacy notice?",
         "Many forms have a box saying you have read it, and won't go without a tick. This ticks that box, and says yes to "
         "a line that asks for nothing else, without showing you the notice first. Anything more, such as arbitration or "
         "text messages, is still shown to you.", (Field("yes", "Yes, accept it for me", "tick"),)),
)
_BY_ID = {f.id: f for f in FACTS}
_OF_COUNTRY = ("work", "move", "pay")            # said of the country they live in, and of no other


@dataclass(frozen=True)
class Sheet:
    facts: dict = field(default_factory=dict)      # as pipeline/wordings.py takes them
    on: dict = field(default_factory=dict)         # when each was last changed
    replaced: dict = field(default_factory=dict)   # when each last took the place of another answer
    words: dict = field(default_factory=dict)      # each as the person would read it


def _kept() -> dict:
    """Every fact as it was saved. Refused when the file can't be read."""
    path = applications.DIR / FILE
    got = (applications._read(path) or {}).get("facts", {})
    if not isinstance(got, dict) or not all(isinstance(r, dict) and _whole(f, _filled(f, r.get("value"))) for f, r in got.items()):
        raise applications._unreadable(path)
    return {f: {**r, "value": _filled(f, r.get("value"))} for f, r in got.items()}


def _filled(fact_id: str, value):
    """A saved value, with what wasn't asked yet when it was saved left empty."""
    if not isinstance(value, dict) or fact_id not in _BY_ID:
        return value
    return {**{f.name: False if f.kind == "tick" else "" for f in _BY_ID[fact_id].fields if not f.need}, **value}


def _whole(fact_id: str, value) -> bool:
    """Is this a value `save` could have written? None is one: a fact they emptied."""
    if value is None or fact_id not in _BY_ID:
        return True
    return isinstance(value, dict) and all(isinstance(v, (str, bool)) for v in value.values()) and all(
        isinstance(value.get(f.name), bool if f.kind == "tick" else str)
        and (f.kind != "choice" or not value[f.name] or value[f.name] in dict(f.choices)) for f in _BY_ID[fact_id].fields)


def _values(kept: dict) -> dict:
    """The saved values that still hold."""
    values = {f: r["value"] for f, r in kept.items() if f in _BY_ID and r.get("value")}
    code = places.country_code(values.get("home", {}).get("country", ""))
    return {f: v for f, v in values.items() if v.get("in", code) == code}


def read(career_ops) -> Sheet:
    """The sheet as forms are answered from it. An unreadable one is said and answers nothing."""
    try:
        kept = _kept()
        values = _values(kept)
        facts = _as_facts(Path(career_ops), values)
    except (Refused, KeyError, TypeError, ValueError, AttributeError) as exc:
        print(f"[answers] {FILE} could not be read ({type(exc).__name__}); every question is asked")
        return Sheet()
    return Sheet(facts, {f: str(kept[f].get("on") or "") for f in facts},
                 {f: str(r.get("replaced") or "") for f, r in kept.items()}, {f: _said(f, values) for f in facts})


def _as_facts(co: Path, values: dict) -> dict:
    out = {f: values[f]["status"] for f in ("work", "move") if f in values}
    out.update({f: True for f in ("adult", "privacy") if f in values})
    if "home" in values:
        out["home"] = wordings.home_of({name.name: values["home"].get(name.name, "") for name in _BY_ID["home"].fields})
    if now := values.get("now"):
        out["now"] = {"employer": now["employer"], "title": now["title"], "still": bool(now.get("still")),
                      "notice": int(now["notice"]) if now.get("notice") else None}
    if before := values.get("before"):
        # The résumé as it was then too: an employer taken off it since is one all the same.
        out["before"] = {"cv": "\n".join([read_text(co / "cv.md"), before.get("cv", "")]),
                         "also": "\n".join([before.get("also", ""), (now or {}).get("employer", "")])}
    if pay := values.get("pay"):
        # A bare amount is a year's pay in the US. Elsewhere it may be a month's, so they have to say.
        out["pay"] = {"text": pay["text"], "country": pay.get("in", ""), "open": pay["open"],
                      "year": wordings.a_year(pay["year"] or (pay["text"] if pay.get("in") == "US" else ""))}
    out.update({f: values[f]["status"] for f in ("bound", "check") if f in values})
    out.update({f: values[f]["status"] == "yes" for f in ("record", "texts") if f in values})
    if "office" in values:
        out["office"] = {k: int(values["office"][k]) for k in ("miles", "days")}
    if "family" in values:
        out["family"] = values["family"]["also"]
    if "start" in values:
        out["start"] = int(values["start"]["weeks"])
    return out


def _country(values: dict) -> str:
    code = places.country_code(values.get("home", {}).get("country", ""))
    return {"US": "the United States", "GB": "the United Kingdom"}.get(code) or (places.country_name(code) if code else "")


def _said(fact: str, values: dict) -> str:
    if fact == "pay":
        return (f"{wordings.NEGOTIABLE}, or " if values[fact]["open"] else "") + values[fact]["text"]
    out = []
    for f in _BY_ID[fact].fields:
        if value := values[fact].get(f.name):
            out.append(f.label if f.kind == "tick" else value if f.kind != "choice" else
                       dict(f.choices).get(value, "").format(country=_country(values)))
    return ", ".join(out)


# ── the page ─────────────────────────────────────────────────────────────────

def page(career_ops) -> list[dict]:
    """Each question as the page asks it, with what was saved, or what the profile says
    of it for the person to save. Refused when the file can't be read."""
    values = _values(_kept())
    country, offers = _country(values), _suggested(Path(career_ops))
    code = places.country_code(values.get("home", {}).get("country", "")) or ""
    out = []
    for fact in FACTS:
        saved = {f.name: values[fact.id].get(f.name, "") for f in fact.fields} if fact.id in values else None
        out.append({"id": fact.id, "in": code if fact.id in _OF_COUNTRY else "", "ask": fact.ask.format(country=country or "the country you live in"), "note": fact.note, "value": saved,
                    "suggested": None if saved else offers.get(fact.id),
                    "first": _first(fact.id, values),
                    "fields": [{"name": f.name, "label": f.label, "kind": f.kind, "need": f.need,
                                "choices": [[v, said.format(country=country or "the country")] for v, said in f.choices]} for f in fact.fields]})
    return out


def _first(fact_id: str, values: dict) -> str:
    """What has to be there before this one can be asked, as a sentence for them."""
    if fact_id not in (*_OF_COUNTRY, "office"):
        return ""
    home = values.get("home")
    if not home or not places.country_code(home.get("country", "")):
        return "Save where you live first."
    if fact_id == "office" and not offices.knows(wordings.home_of(home)):
        return f"We don't know where {home.get('city') or 'your town'} is, so no distance can be measured from there."
    return ""


def _suggested(co: Path) -> dict:
    profile = handoff._load_yaml_or_empty(co / "config" / "profile.yml")
    where, comp = handoff._dsect(profile, "location"), handoff._dsect(profile, "compensation")
    home = {k: str(where.get(k) or "").strip() for k in ("city", "state", "country")}
    pay = str(comp.get("target_range") or "").strip()
    return {**({"home": home} if any(home.values()) else {}), **({"pay": {"text": pay}} if pay else {})}


def save(career_ops, fact_id: str, value: dict | None) -> None:
    """Keep the person's answer to one fact; None forgets it, and so does one they
    emptied. Refused, with a sentence for them, when it isn't one, and when the file there
    is can't be read. An application they approved with another answer in it is held back."""
    if (fact := _BY_ID.get(fact_id)) is None:
        raise Refused("That isn't one of the questions here. Reload the page.")
    with applications.changing:
        kept = _kept()
        was = kept.get(fact_id) or {}
        if value and was.get("value") and not any(value.get(f.name) for f in fact.fields):
            value = None
        new = None if value is None else _checked(Path(career_ops), fact, value, _values(kept))
        now = datetime.now().isoformat(timespec="seconds")
        same = not was.get("value") or new == was["value"] or _same(fact_id, was["value"], new)
        kept[fact_id] = {"value": new, "on": now, "replaced": was.get("replaced", "") if same else now}
        applications._write(applications.DIR / FILE, {"facts": kept})
        if new != was.get("value"):
            applications.hold_approved(applications.ANSWERS_CHANGED)


def _same(fact_id: str, was: dict, new: dict | None) -> bool:
    """Does what they approved before still go with this, as it does after a corrected ZIP
    code, or once "Negotiable" is said where no amount is asked for?"""
    what = {"home": ("city", "state", "country"), "pay": ("text", "year", "in")}.get(fact_id)
    return bool(new and what) and all(was.get(k) == new.get(k) for k in what)


def _checked(co: Path, fact: Fact, value: dict, values: dict) -> dict:
    out = {}
    for f in fact.fields:
        given = value.get(f.name)
        if f.kind == "tick":
            given = given is True
        else:
            given = str(given or "").strip()
            given = given if f.kind == "long" else " ".join(given.split())
            if len(given) > (most := LONG_CHARS if f.kind == "long" else LINE_CHARS):
                raise Refused(f"“{f.label}” takes {most:,} characters at most.")
            if f.kind == "choice" and given and given not in dict(f.choices):
                raise Refused("Choose one of the answers there.")
        if f.need and not given:
            raise Refused("Choose an answer first." if f.kind == "choice" else f"Tick “{f.label}” first." if f.kind == "tick" else
                          f"Fill in “{f.label}” first.")
        out[f.name] = given
    if fact.id == "home":
        code = places.country_code(out["country"])
        if not code:
            raise Refused("We don't know that country. Write its name in full, such as United States.")
        if regions := places._country(code).regions if code in ("US", "CA") else None:
            region = "state" if code == "US" else "province"
            if not out["state"]:
                raise Refused(f"Fill in your {region} too.")
            if places.key(out["state"]) not in regions:
                raise Refused(f"We don't know that {region}. Write its name in full.")
    elif fact.id in _OF_COUNTRY:
        if not (code := places.country_code(values.get("home", {}).get("country", ""))):
            raise Refused("Save where you live first.")
        if value.get("in", code) != code:        # a page from before they moved asked about another
            raise Refused("Where you live has changed since this was asked. Close My answers and open it again.")
        out["in"] = code
        if out.get("year") and not wordings.a_year(out["year"]):
            raise Refused("Write one amount for a whole year there, such as 95000.")
    elif fact.id == "office":
        if first := _first(fact.id, values):
            raise Refused(first)
    elif fact.id == "before":
        out["cv"] = read_text(co / "cv.md")
        if not out["cv"].strip():
            raise Refused("There is no résumé here to check employers against yet. Add yours in ⚙ Setup first.")
    return out
