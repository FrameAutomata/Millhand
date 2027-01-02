"""Can they come to the office? The questions about that, and about living near one, and the
answer as that form takes it. Code only; nothing here reads or writes a file.

A question is read sentence by sentence, with what stands beside it and its help text. Each
town, distance and number of days is taken out first, and what is left of a sentence has to
be one of the sentences below (`_ASKS`, `_SAYS`) from its first word to its last. They are
put together from parts that each mean one thing: a place to come to, a number of days,
where somebody lives. A sentence with anything else in it ("travel", "weekends", "each of
our offices") is none of them, and then the question is the person's to answer.

It is a yes only when EVERYTHING the sentences name holds: each office within the distance
they gave, each town one they live in, and no more days than they said. What doesn't hold is
theirs, never a no, as people do move. The one no told is about living somewhere that is
clearly far away.

Distances are between the middles of two towns (pipeline/places.py), so where a few miles
decide, it is theirs to answer."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field, replace
from functools import lru_cache

from pipeline import places
from pipeline import wordings as w

_HYBRID_DAYS, _EVERY_DAY = 3, 5      # what is meant when no number is said
_ACROSS = 10                         # miles from the middle of a town to its edge
_AREA_MILES, _FAR_MILES = 20, 75     # surely inside "the Dallas area"; surely outside it
_OFFICE_AREA = 35                    # an office somewhere in an area may be this far from its middle
_NOWHERE = 99_999.0                  # one that may be in another country
_NEARBY = 40                         # "near", however far they would travel
_MOST_CHOICES = 60


@dataclass(frozen=True)
class Spot:
    """A town that a question or a posting names."""
    name: str                        # as pipeline/places.py keys it
    region: str | None = None        # "?" when it could be one of two
    area: bool = False               # the towns around it too
    also: tuple = ()                 # the other middles of that area
    called: str = ""                 # as the form wrote it, when that is a name from `_ALSO`


# ── what is taken out of a sentence first ────────────────────────────────────

_BAY, _DFW = (("oakland", "CA"), ("san jose", "CA")), (("fort worth", "TX"),)
_ALSO = {  # what towns are called on forms, in the US: the town, its state, an area?, its other middles
    "sf": ("san francisco", "CA", False, ()), "nyc": ("new york", "NY", False, ()), "new york city": ("new york", "NY", False, ()),
    "manhattan": ("new york", "NY", False, ()), "la": ("los angeles", "CA", False, ()),
    "dc": ("washington", "DC", False, ()), "washington dc": ("washington", "DC", False, ()), "d c": ("washington", "DC", False, ()),
    "washington d c": ("washington", "DC", False, ()), "dfw": ("dallas", "TX", True, _DFW), "dallas fort worth": ("dallas", "TX", True, _DFW),
    "bay": ("san francisco", "CA", True, _BAY), "sf bay": ("san francisco", "CA", True, _BAY), "san francisco bay": ("san francisco", "CA", True, _BAY),
    "twin cities": ("minneapolis", "MN", True, (("st paul", "MN"),)), "raleigh durham": ("raleigh", "NC", True, (("durham", "NC"),))}
_ALSO = {places.key(k): v for k, v in _ALSO.items()}         # "Fort" is "ft" there
_TWINS = re.compile(r"(?i)\b(Dallas|Raleigh)\s*[-/&\u2013]\s*((?:Fort|Ft\.?) Worth|Durham)\b")
_WORD = re.compile(r"[^\W\d_][\w.'-]*")
_AROUND = re.compile(r"(?i)\s*(?:(?:metro(?:politan)?|greater|bay)\s+){0,2}(?:area|region|metroplex|metro)\b")
_COUNTRY = r"(?:,?\s*(?:USA?|United States(?: of America)?|Canada)\b)?"
# Between two towns of one list.
_AND = re.compile(r"(?i)\s*(?:[,;/|]\s*)?(?P<w>and/or\b|or\b|and\b|&)?\s*(?:(?:in|the|either)\s+){0,2}")
_ROAD = re.compile(r"\b\d{1,6}(?:\s+(?:[NSEW]\.?|(?!(?:Nights?|Days?|Hours?|Weeks?|Weekends?|Months?|Years?|On|At|In|To|And|Or)\b)[A-Z][\w.'-]*|\d{1,3}(?:st|nd|rd|th))){1,4}"
                   r"\s+(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Boulevard|Way|Dr|Drive|Ln"
                   r"|Lane|Pkwy|Parkway|Plaza|Hwy|Highway|Expressway|Expy|Freeway|Fwy|Court|Ct|Circle|Place|Pl|Square|Sq)\b\.?,?(?:\s*(?:Suite|Ste|Floor"
                   r"|Fl|Unit)\.?\s*\w{1,5},?)?\s*(?=_at\d+_)")

_NUMBER = {n: i for i, n in enumerate("zero one two three four five".split())}
_N = r"(?:\d(?=x\b)|(?:\d|one|two|three|four|five)\b)"
_LEAST = r"(?:\b(?:at least|(?:a )?minimum(?: of)?|up to|about|around|approximately|roughly|(?:an )?average of)\s+)?"
_A_WEEK = r"(?:/|an?\b|as\b|per\b|each\b|every\b|in a\b)\s*(?:work)?(?:week\b|wk\b)|(?:work)?weekly\b"
_A_MONTH = r"(?:/|an?\b|per\b|each\b|every\b|in a\b)\s*month\b"
_COUNTED = (rf"{_LEAST}(?:\b(?:once or twice|once|twice)\s*(?:{_A_WEEK}|{_A_MONTH})"
            rf"|\b(?:\d(?=x\b)|(?:\d|one|two|three|four|five)\b)\+?\s*(?:\(\d\)\s*)?(?:(?:-|\u2013|to|or)\s*{_N}\+?\s*)?(?:-\s*)?(?:(?:full\s+)?(?:work)?days?\b(?:\s*(?:{_A_WEEK}|{_A_MONTH}))?"
            rf"|(?:x|times?)\s*(?:{_A_WEEK}|{_A_MONTH})))")
_DAY = r"(?:Mon(?:day)?s?|Tue(?:s(?:day)?)?s?|Wed(?:nesday)?s?|Thu(?:rs?(?:day)?)?s?|Fri(?:day)?s?)\b\.?"
_TO = r"(?:-|\u2013|\u2014|\bto\b|\bthrough\b|\bthru\b)"
_NAMED = (rf"(?-i:\b{_DAY}(?:\s*(?:(?:,|/|&|\band\b){{1,2}}\s*(?:\band\b\s*)?|{_TO})\s*{_DAY}){{0,5}}"
          r"|\b(?:M|Tu?|W|Th|F)(?:/(?:M|Tu?|W|Th|Fr?)\b){1,4})")
_ANY_DAYS = rf"(?:{_COUNTED}|{_NAMED})"
_HOME = r"(?:work(?:ing)?\s+)?(?:remote(?:ly)?|from home|at home|WFH)"
_AT_HOME = re.compile(rf"(?i)(?:\s*(?:,|\band\b|\bwith\b|\bwhile\b|\bwhere you(?:'ll| will| can)?\b)){{0,2}}\s*(?:(?:the|an?|some)\s+)?(?:(?:option|flexibility|ability|able)\s+to\s+)?"
                      rf"(?:\b{_HOME}\s+(?:on\s+|for\s+)?(?:(?P<rest>(?:the\s+)?(?:remaining|other|rest)\b(?:\s+of)?(?:\s+the)?(?:\s+(?:{_N}\s+)?days?)?(?:\s+(?:of the|in the|an?|per) week)?(?:\s+week)?"
                      rf"|all other days(?: of the week)?)|(?P<a>{_ANY_DAYS}))|(?P<b>{_ANY_DAYS})\s+\b{_HOME}(?!\w)(?!\s*(?:on\s+|for\s+)?{_ANY_DAYS}))"
                      r"|\s*,?\s*\bwith (?:the|an) (?:option|flexibility|ability) to work (?:from home|remotely)(?=\s*[.?!)]*\s*$)")
_BETWEEN = re.compile(rf"(?i)\bbetween\s+({_DAY}|{_N})\s+and\s+({_DAY}|{_N})")
_EVERY = re.compile(r"(?i)\b(?:every\s+(?:single\s+)?(?:work|week|business\s+)?day|each\s+(?:work|business\s+)?day|daily|everyday)\b")
_WHOLLY = re.compile(r"(?i)\b(?:entirely|fully|100\s?%)\s+(?=onsite|inperson|in[- ](?:the )?office)")
_FULL_TIME = re.compile(r"(?i)\bfull[- ]?time\b,?\s*(?P<role>(?=(?:(?:hybrid|onsite|inperson)\s+)?(?:role|position|job|opportunity|employees?)\b))?")
_SHARE = re.compile(r"(?i)\b(\d{1,3})\s?%\s+of\s+(?:the|your)\s+(?:time|week)\b")
_MILES = re.compile(r"(?i)\b(?P<n>\d{1,3})[\s-]*(?:(?P<km>km(?:'?s)?|kilomet(?:er|re)s?)|miles?|mi)\b(?:\s+radius)?")


@dataclass
class _Read:
    """One sentence, or one choice, and what it names. In `text` each list of towns is
    _at0_, _at1_ ..., a number of days _days_ and a distance _miles_."""
    text: str
    towns: list = field(default_factory=list)       # [(the towns of one list, "or" | "and" | "" when only commas part them)]
    days: list = field(default_factory=list)        # in the office, in a week
    home: list = field(default_factory=list)        # at home
    miles: list = field(default_factory=list)
    moves: bool = False                             # "or willing to relocate" was there


def _how_many(said: str, home: bool = False) -> int | None:
    """The days in a week that "3-4 days a week" or "Mon-Wed and Fri" comes to: the most it
    can be, or for days at `home` the least. None for a list that may hold office days too."""
    if n := re.search(rf"(?i)\b(once|twice|{_N})(?:\s*\(\d\))?(?:\s*(?:-|\u2013|to|or)\s*(twice|{_N}))?", re.sub(r"\+", "", said)):
        each = [{"once": 1, "twice": 2}.get(v.lower()) or int(_NUMBER.get(v.lower(), v if v.isdigit() else 9)) for v in n.groups() if v]
        month = re.search(r"(?i)month", said)
        return (min(each) // 4 if month else min(each)) if home else -(-max(each) // 4) if month else max(each)
    names = re.findall(_DAY, said)
    if home and len(names) > 2:                  # "Mon-Thu, Fri remote"
        return None
    order, got, last, ranged = "mo tu we th fr".split(), set(), None, False
    for part in re.findall(rf"[A-Za-z]+|[-\u2013\u2014]", said):
        if part.lower() == "and":
            continue
        if re.fullmatch(_TO, part, re.I):
            ranged = True
            continue
        day = next(i for i, d in enumerate(order) if d.startswith(part.lower()[:2]))
        got |= set(range(last, day + 1)) if ranged and last is not None and last < day else set(range(5)) if ranged else {day}
        last, ranged = day, False
    return len(got)


def _days_out(text: str, into: _Read) -> str:
    def at_home(m):
        if m["rest"]:
            return " "
        if m["a"] or m["b"]:
            if (n := _how_many(m["a"] or m["b"], home=True)) is None:
                return " unclear "
            into.home.append(n)
        return " "

    def office(n):
        def put(m):
            if re.fullmatch(rf"(?i){_DAY}", m[0]) and not m[0].lower().endswith("days") and not re.search(r"(?i)\b(?:every|each) $", text[:m.start()]):
                return m[0]                      # "on Monday" may be the one they'd meet
            into.days.append((m.start(), n(m)))
            return f" _days{len(into.days) - 1}_ "
        return put

    text = re.sub(r"(?i)\b(within (?:an? )?(?:reasonable )?)(?:daily|day[- ]to[- ]day) (?=commut)", r"\1", text)
    text = _BETWEEN.sub(r"\1 to \2", text)
    text = _AT_HOME.sub(at_home, text)
    text = _WHOLLY.sub(office(lambda m: _EVERY_DAY), text)
    text = _FULL_TIME.sub(lambda m: " " if m["role"] is not None else office(lambda m: _EVERY_DAY)(m), text)
    text = _SHARE.sub(office(lambda m: -(-int(m[1]) // 20)), text)
    text = re.sub(rf"(?i){_ANY_DAYS}", office(lambda m: _how_many(m[0])), text)
    text = _EVERY.sub(office(lambda m: _EVERY_DAY), text)
    # "3 days a week (Tuesday to Thursday)" says it twice; "Monday here and Tuesday there" is two.
    found = [n for _, n in into.days]
    while m := re.search(r"_days(\d+)_[\s(,:;\u2013\u2014-]*(?:(?:on|every|i\.e\.,?)\s+)?_days(\d+)_\)?", text):
        if found[int(m[1])] != found[int(m[2])]:
            break
        text = text[:m.start()] + f"_days{m[1]}_" + text[m.end():]
    into.days = [found[int(n)] for n in re.findall(r"_days(\d+)_", text)]
    return re.sub(r"_days\d+_", "_days_", text)


def _towns_out(text: str, code: str, into: _Read) -> str:
    here, found = places._country(code), []
    text = _TWINS.sub(lambda m: f"{m[1]} {'Fort Worth' if m[2][0] in 'Ff' else m[2]}", text)
    words = list(_WORD.finditer(text))
    states = "|".join(sorted((re.escape(k) for k in here.regions if len(k) > 2), key=len, reverse=True)) or "(?!)"
    i = 0
    while i < len(words):
        got = None
        for n in range(min(4, len(words) - i), 0, -1):
            first, last = words[i], words[i + n - 1]
            raw = text[first.start():last.end()]
            if not raw[0].isupper() or not last[0][0].isupper() or re.search(r"[^\w\s.'-]|\.\s+(?![A-Z]\b)", raw) and "St. " not in raw:
                continue
            key = places.key(raw).removesuffix(" s")
            around = key.startswith("greater ")
            key = key.removeprefix("greater ")
            if key in _ALSO and code in ("US", "CA") and (len(key) > 2 or raw.replace(".", "").isupper()):
                name, state, area, also = _ALSO[key]
                if key == "bay" and not _AROUND.match(text, last.end()):
                    continue
                got = Spot(name, places._country("US").regions[state.lower()] if code == "US" else "?", area or around, also, key), last.end()
            elif key in _NO_TOWN or key not in here.towns and key not in w._towns():
                continue
            elif (key in here.regions or places.country_code(key)) and key != "new york" and not re.match(r",? [A-Z]{2}\b", text[last.end():]):
                continue                         # "Indiana" is a town too, in Pennsylvania
            else:
                got = Spot(key, None, around), last.end()
            break
        if not got:
            i += 1
            continue
        spot, end = got
        start = words[i].start()
        if m := re.search(r"(?i)\bgreater\s+$", text[:start]):
            spot, start = replace(spot, area=True), m.start()
        m = (re.compile(rf",?\s*(?:(?P<s>[A-Z]{{2}})\b(?!\s*[a-z'])|(?P<name>{states})\b){_COUNTRY}(?:\s+\d{{5}}\b)?").match(text, end)
             or re.compile(r",?\s+(?P<s>[A-Z]{2})\b(?P<name>)").match(text, end) or re.compile(rf",?\s*(?P<name>{states})\b(?P<s>){_COUNTRY}", re.I).match(text, end))
        region = here.regions.get((m["s"] or m["name"] or "").lower()) if m else None
        if region and any(t[0] == region for t in here.towns.get(spot.name, ())) and spot.region in (None, region):
            spot, end = replace(spot, region=region), m.end()
        elif m and not region and m["s"] and ("," in m[0] or m["s"] == "UK" or m["s"].lower() in places._country("CA").regions):       # "Vancouver, BC"
            spot, end = replace(spot, region="?"), m.end()
        elif (m := re.compile(r",\s*([A-Z][\w. ]+?)(?=[\s]*(?:[,.;:?!)(]|$))").match(text, end)) and (there := places.country_code(m[1])):
            spot, end = replace(spot, region=spot.region if there == code else "?"), m.end()
        if m := _AROUND.match(text, end):
            spot, end = replace(spot, area=True), m.end()
        found.append((start, end, spot))
        while i < len(words) and words[i].start() < end:
            i += 1
    out, done = [], 0
    for start, end, spot in found:
        joined = _AND.fullmatch(text, done, start) if out and re.search(r"(?i)[,;/|&]|\b(?:and|or)\b", text[done:start]) else None
        if joined:
            towns, how = into.towns[-1]
            said = (joined["w"] or "").lower()
            into.towns[-1] = ([*towns, spot], "or" if "or" in (how, said) or said == "and/or" else "and" if said or how == "and" else "")
        else:
            out += [text[done:start], f" _at{len(into.towns)}_ "]
            into.towns.append(([spot], ""))
        done = end
    return "".join(out) + text[done:]


# Words that start a sentence or name a thing on a form, and are towns somewhere too.
_NO_TOWN = w._set("""are is am was it i you your we our us this that these those there the a an of at in into to from out within for on near as by with and or either both be been do does can
    could will would may if so yes no please also now able willing open office offices hub hq headquarters site hybrid role position job posting day days week full time schedule model
    policy must live based local currently central main downtown area city cities relocation remote note team company mobile mission union""")


def _read(raw: str, code: str, company: str) -> _Read:
    got = _Read("")
    text = re.sub(r"(?i)(?<=[a-z])\(s\)", "", w._bare(w._said(raw.replace("_", " ")))[:w._LABEL])
    if " " in company.strip():                   # "Dallas Foods" is no town
        text = re.sub(rf"(?<!\w){re.escape(w._bare(w._plain(company)))}(?!\w)", company.casefold(), text)
    text = re.sub(r"(?i)\bon[- ]?site\b", "onsite", re.sub(r"(?i)\bin[- ]?person\b", "inperson", re.sub(r"(?i)\bin[- ](?=offices?\b)", "in ", text)))

    def mile(m):
        got.miles.append(float(m["n"]) * (0.62 if m["km"] else 1))
        return " _miles_ "

    text = _towns_out(_days_out(_MILES.sub(mile, text), got), code, got)          # days first: "Wednesday" is nobody's office
    text = re.sub(r"\s+", " ", _ASIDE.sub(" ", w._norm(_ROAD.sub("", text), company))).strip()
    text, moves = _OR_MOVE.subn(r"\1", text)
    got.moves = bool(moves or _MOVING.search(text))
    text = re.sub(r"\s+", " ", _WHEN_MOVING.sub("", _MOVING.sub(" ", text)) if got.moves else text).strip()
    # "located in, or planning to move to be in, X"; "located in and willing to work in X"
    got.text = _SAME_PLACE.sub(r"\1 in \3 and \2 to work in \3", re.sub(r"\bwithin(?: to be)? within\b", "within", text))
    return got


# ── the sentences it knows ───────────────────────────────────────────────────

def _or(*ways) -> str:
    return "(?:" + "|".join(ways) + ")"


_AT = r"_at\d+_"
_ADV = r"(?:(?:currently|presently|now|primarily|physically|already|also|both) ){0,2}"
_CAN = r"(?:able|willing|open|comfortable|available|prepared|ready|happy|okay|ok|fine)"
_CANS = rf"{_CAN}(?: and {_CAN})*"
_JOB = r"(?:role|position|job|opportunity|posting|job posting)"
_HERE = r"(?:hybrid|onsite|in office|inperson)"                   # how it is worked
_SOME = r"(?:hybrid|onsite|in office|inperson|office|location|attendance|commute|work|working|workplace|collaborative)"
_THING = (r"(?:schedule|model|policy|arrangement|environment|setting|setup|set up|capacity|basis|format|structure|cadence|status|rhythm|requirements?|expectations?"
          r"|attendance|presence|work|collaboration)")
_ANY = r"(?:hybrid|onsite|in office|inperson|office|location|attendance|commute|work|working|schedule|model|policy|arrangement|environment|setting|setup|requirements?|expectations?)"
_DET = r"(?:(?:either )?(?:one of )?(?:our|the|this|an?|your|_co_(?: 's)?)(?: _co_(?: 's)?)? )"
_BIG = r"(?:(?:corporate|main|central|downtown|local|new|primary|physical|designated) ){0,2}"
_LISTED = r"(?: (?:listed|posted|specified|stated|indicated|mentioned)(?: above| (?:in|on) (?:the|this) job (?:description|posting))?)"
_OFFICE = (rf"{_DET}?{_BIG}(?:{_AT} )?(?:based )?{_BIG}(?:(?:hq|headquarters|hub|office) )?(?:offices?|hq|headquarters|hubs?|workplace|worksite|(?:office|hub) locations?)(?: location)?"
           rf"(?:{_LISTED}| (?:(?:located |based )?(?:in|at) )?(?:downtown )?{_AT}| (?:for|of) (?:the|this) {_JOB}| listed (?:in|on) the job description| where the {_JOB} is (?:listed|posted|based|located))?")
_SITE = (rf"(?:the|this|that)(?: (?:specified|stated|listed|posted|job|role's|job's|work)){{0,3}} location(?: (?:of|for) (?:the|this) (?:listed )?{_JOB})?{_LISTED}?"
         rf"(?: where (?:the|this) {_JOB} is (?:posted|listed|located|based))?")
_PLACE = _or(_OFFICE, _SITE, rf"(?:the )?(?:downtown )?{_AT}", rf"{_DET}{_AT} (?:location|site|campus)")
_WEEK = r"(?: (?:an?|as|per|each|every) week)?"
_HOW = (rf"(?:onsite|inperson|in(?:to)? the office|in an? office(?: (?:setting|environment))?|in office|hybrid"
        rf"|(?:on|in|under|with|within) (?:an?|our|the|this|your|_co_(?: 's)?)(?: (?:encouraged|flexible|current|{_HERE})){{0,2}}? {_HERE}(?: {_SOME}){{0,3}} {_THING})")
_WHY = (rf"(?:for (?:this|the|your) {_JOB}|in this {_JOB}|(?:if|once|when) (?:you are |you're )?(?:hired|selected)|once you join|upon hire|per this schedule|(?:each|per|every) week"
        rf"|on (?:these|those) days|as part of this {_JOB}|as required (?:for|by) (?:this|the) {_JOB}|without relocation(?: assistance)?)")
_PART = rf"(?: (?:and )?(?:{_HOW}|(?:in|at|from|to|into|out of|within|near) {_PLACE}|(?:(?:for|on|of|at|between|every|each) )?_days_{_WEEK}|{_WHY}))"
# Coming in: "work onsite 3 days a week", "commute to our Dallas office", "come in every day".
_COME = (rf"(?:(?:reliably )?(?:commute and work|work|working|come|coming|commute|commuting|report|reporting|be present|being present|be|being|get|go|going|join us|joining us){_PART}{{1,6}}"
         rf"|(?:come|coming) in{_PART}{{0,5}}|(?:attend|attending)(?: {_PLACE})?{_PART}{{0,4}})(?: to (?:work|be){_PART}{{1,4}})?")
# What they are asked to agree to: "this schedule", "our hybrid policy", never "the requirements" of a job.
_TERMS = (rf"(?:(?:this|that|these|those)(?: {_SOME}){{0,3}} {_THING}|(?:the|our|an?|your)(?: {_SOME}){{0,3}}? {_HERE}(?: {_SOME}){{0,3}} {_THING}|an? {_HERE} {_JOB}|{_HERE}(?: work)?"
          rf"|(?:our|the|an?) {_HERE} {_HERE} {_THING})(?:{_PART}|(?: if)? hired){{0,4}}")
_MEET = rf"(?:(?:(?:commit|committing|adhere|adhering|comply|complying|agree) (?:to|with)|meet|meeting|accommodate|support|accept|follow|work|working|do) (?:{_TERMS}|this|that)|(?:commit|committing) to {_COME})"
_FINE = rf"(?:aware of and )?{_CANS}(?: (?:to|with|for))?(?: {_COME}| {_MEET}| {_TERMS}| this| that)"

# Living there: what is inside `live` is about their home, and everything else about an office.
_LV = r"(?:live|living|reside|residing|based|located|local|situated)"
_REACH = (r"(?:(?:an?|the) )?(?:(?:reasonable|easy|comfortable|close) ){0,2}(?:commut(?:e|ing|able)(?: (?:distance|proximity|range))?|distance|proximity"
          r"|_miles_(?: commuting distance)?)")
_OF = rf"(?: (?:of|from|to) (?:(?:either|downtown|the|a hub city|one of (?:the|our) (?:hubs|offices|locations)) ){{0,3}}(?:{_AT}|{_PLACE}|one of the two job locations|any of this job's listed hiring locations))?"
_ONE_OF = (r"(?:one|any|either) of (?:the )?(?:following|these|our|our listed)?(?: (?:cities|locations|areas|places|metros|metro areas|metropolitan areas|markets|hubs|hub cities))?")
_LIVE = (rf"(?:(?:{_LV} )?(?:within|with|in|at) {_REACH}{_OF}|{_LV} (?:(?:in or )?near|close to) {_PLACE}|local to {_OFFICE}|{_LV}(?: (?:in|to|at|within|near))?(?: {_ONE_OF})? (?:the )?(?:city of )?{_AT}"
         rf"|{_LV} {_ONE_OF}"
         rf"|{_LV} (?:in|to|at) (?:{_SITE}|{_ONE_OF}|(?:the|this) (?:same )?(?:area|city)(?: where (?:the|this|our) (?:office|{_JOB}) is (?:located|based|posted))?)(?: or within {_REACH}{_OF})?|{_AT} based|{_LV} (?:nearby|locally)|local)")
_TOO = rf"(?: and (?:(?:are )?you |be |am |i am |i'm )?(?:{_ADV}{_CANS} (?:to|with) (?:{_COME}|{_MEET})|(?:can|will) {_COME}|(?:can|will) {_MEET}|(?:understand|accept) {_TERMS}))"

_SAY = r"(?:confirm|acknowledge|note|understand|agree)"
_WE = rf"(?:we|our team|this team|the team|_co_|(?:our |all |_co_ )?(?:employees|team members)(?: (?:local|based) (?:to|in) {_AT})?)"
_YOU = rf"(?:you|i|candidates|the person in this {_JOB})"             # of whom "based in" says where they live
_IT = rf"(?:this|it|(?:this|the|our) (?:{_HERE} )?{_JOB}|the expectation(?: for this {_JOB})?|(?:the |our )?in office schedule)"
_MUST = r"(?:must|will|will need to|need to|needs to|should|(?:will be|are|is) (?:required|expected|asked) to|'ll be expected to)"
_HAS = rf"(?:(?:an?|our|the|regular) )?(?:{_SOME} ){{0,3}}?{_HERE}(?: {_SOME}){{0,3}}(?: {_THING})?{_PART}{{0,5}}"
_FACT = _or(
    rf"(?:{_IT}|{_WE}|we're) ?(?:is|are|will be|is to be)?(?: (?:an?|our))?(?: _days_)?(?: {_HERE}){{0,2}}(?: (?:{_JOB}|team|company))?(?: (?:based|located))?{_PART}{{0,6}}",
    rf"(?:{_IT}|{_WE}) (?:requires?|will require|involves?|follows?|operates?|works?|have|has|uses?|offers?)(?: (?:on|under|in|with))?(?: (?:you|me|employees) to| that you(?: physically)?)? "
    rf"(?:{_COME}|{_HAS}|_days_{_WEEK}{_PART}{{0,5}}|(?:be )?(?P<live0>{_LIVE}))",
    rf"(?:{_WE}|{_YOU}) ?{_MUST} (?:{_COME}|{_MEET}|(?:be )?(?P<live1>{_LIVE}))",
    rf"(?:{_WE}) (?:work|operate|come|commute){_PART}{{1,6}}", rf"(?:the|our) expectation(?: for (?:this|the) {_JOB})? is (?:to|that you(?: will)?) {_COME}")
_MORE = rf"(?: and (?:requires?|involves?|follows?) (?:{_COME}|{_HAS}|_days_{_WEEK}{_PART}{{0,5}})| (?:and|where|since|so|as) {_FACT.replace('live0', 'live2').replace('live1', 'live3')}| (?:with|requiring) (?:{_HAS}|{_COME}))"
_FACTS = rf"{_FACT}{_MORE}?(?: requiring (?:{_HAS}|{_COME}))?"
_FITS_YOU = (rf"(?:(?:works?|be doable|be okay|be ok|be fine|be possible|be acceptable|doable|okay|ok|fine|possible|acceptable) (?:for|with|to) you|suit you|(?:be )?(?:acceptable|okay|ok|doable)"
             rf"|align with your expectations(?: for this {_JOB})?|meet your expectations|(?:be )?something (?:that )?you(?:'re| are| would be|'d be)? (?:{_CANS} (?:with|to|to do|doing)|can (?:do|commit to|accommodate)))")
_IF = rf"(?:(?:if (?:hired|selected|offered the {_JOB}|(?:the|a|this) {_JOB} is (?:posted|based|located) in {_AT})) )?"

# The questions that a yes is the good answer to ...
_ASKS = (
    rf"{_IF}(?:are|would|will|could) (?:you )?{_ADV}(?:be )?{_ADV}{_FINE}",
    rf"{_IF}(?:can|could|will) you {_ADV}(?:be )?(?:{_COME}|{_MEET})",
    rf"(?:are|do) you {_ADV}(?P<live>{_LIVE}|in (?:the )?{_AT})(?P<too>{_TOO})?(?: to meet {_TERMS})?(?: {_WHY})?",
    rf"{_IF}(?:is|does|would|will) (?:(?:this|that|it)(?: {_ANY}){{0,4}}|{_TERMS}) {_FITS_YOU}",
    rf"(?:(?:can|could|would) you |do you |we (?:just )?want to |by selecting yes you |i )?(?:please )?{_SAY}(?: and {_SAY})*(?: (?:to )?(?:{_TERMS})"
    rf"|(?: that)? (?:(?:you(?: are| will be| would be)|you're) {_ADV}(?:{_FINE}|aware of {_TERMS})|you (?:can|will|would) (?:{_COME}|{_MEET})"
    rf"|(?:you|i|you are|you're|i am|i'm) {_ADV}(?P<live>{_LIVE})(?P<too>{_TOO})?|your (?:ability|willingness) to (?:{_COME}|{_MEET})"
    rf"|this(?: {_ANY}){{0,4}} (?:will |would |is )?{_FITS_YOU}|i (?:can|will) (?:{_COME}|{_MEET})|i(?: am|'m) {_FINE}|{_FACTS}))",
    rf"(?:i am|i'm) {_ADV}{_FINE}|i (?:can|will) (?:{_COME}|{_MEET})|(?:i am|i'm|i) {_ADV}(?P<live>{_LIVE})(?P<too>{_TOO})?")
# ... and what may stand beside one, or under it.
_SAYS = (
    _FACTS, rf"please note(?: that)? {_FACTS}", rf"(?:{_JOB}|hybrid|{_HERE} {_JOB}){_PART}{{1,6}}", rf"{_HOW}{_PART}{{0,5}}", rf"_days_{_WEEK}{_PART}{{1,5}}", _PLACE, rf"must be (?P<live>{_LIVE})",
    rf"(?:you're|you are) applying (?:for|to) an? (?:{_AT} based )?(?:{_HERE} )?{_JOB}")
# A choice that is more than a yes.
_OPTION = tuple(rf"(?:(?:yes|n a|not applicable) )?{p}" for p in (
    rf"(?:(?:i am|i'm|am) )?{_ADV}{_FINE}(?: and {_MEET})?", rf"i (?:can|will|would) (?:{_COME}|{_MEET})",
    rf"(?:(?:i am|i'm|i|i do) )?{_ADV}(?P<live>{_LIVE}|{_LV} (?:here|there))(?P<too>{_TOO})?",
    rf"i {_SAY}(?: and {_SAY})*(?: (?:to )?(?:{_TERMS}|this))?(?: and (?:can|will|agree to|accept|am able to) {_MEET})?", r"(?:this |that )?works for me", rf"{_AT}{_PART}{{0,5}}"))
_BARE_YES = re.compile(r"yes(?: (?:i (?:can|am|do|will|would|agree|understand|acknowledge|confirm|accept)))?|i (?:can|am|do|will|agree|accept)")

# Said beside such a question, and changing nothing in it.
_ASIDE = re.compile(r"\bfor most teams\b|\bp s$|\b(?:p s )?remote (?:candidates?|applicants?|applications?) (?:will|can) ?not be considered\b|\bthis is not a remote (?:role|position|job)\b"
                    r"|\b_co_ (?:will|does) not (?:provide|offer) relocation assistance(?: for this (?:role|position))?\b|^please note(?= _at| we| this| our)"
                    r"|\bthis (?:role|position) does not offer relocation assistance\b"
                    r"|\b(?:please note )?(?:that )?we are (?:not able|unable) to (?:provide|offer) relocation assistance(?: at this time| for this (?:role|position))?\b")
_NOTHING = re.compile(r"(?:p s|please note|relocation|in office schedules are set by location and team|at _co_ we value inperson collaboration(?: and a strong work ethic)?|hybrid work environment)?")
_GO = r"(?:willing and able|open and willing|willing|open|able|planning|prepared|plan|intend|happy|ready)"
_MOVING = re.compile(rf"\b(?:and )?or (?:(?:are|would|will|can|could) you (?:be )?|(?:be|are) )?(?:(?:currently )?{_GO} )?(?:to )?(?:commute or )?(?:be )?relocat(?:e|ing|ion)\b"
                     r"(?: (?:there|here|to be|yourself))?(?=(?: to)?\b)(?: to(?: the area$| (?=(?:_at|the|this|our|one|an?\b|be))))?|\b(?:and )?relocating if (?:necessary|needed|required)\b")
_SAME_PLACE = re.compile(rf"\b({_LV}) in and ({_CANS}) to work (?:in|from) (.+)$")
_OR_MOVE = re.compile(r"\b(commut(?:e|ing)) (?:and )?or relocat(?:e|ing)\b(?= to\b)")
_WHEN = (r"(?: upon (?:successful completion of the interview process and )?(?:receiving an offer|an offer|hire)| (?:before|prior to) (?:your |the )?(?:start(?: date)?|starting)(?: of the (?:role|job))?| (?:for|to) (?:this|the) (?:role|position|job|opportunity)"
         r"| at your own expense| if (?:necessary|needed|required))")
_WHEN_MOVING = re.compile(rf"{_WHEN}+$")
_JOINED = re.compile(r"(?i)\s*[,;:\u2013\u2014-]\s+(?=(?:are|can|could|will|would|do|does|is) (?:you|this|that)\b|(?:please|we want to) confirm\b)|(?<=\w): (?=(?-i:[a-z\d]))")
_MOVE_TO = rf"relocat(?:e|ing|ion)(?: there| to (?:{_PLACE}|(?:the|this) area))?{_WHEN}{{0,2}}"
_WOULD = rf"(?:(?:are|would|will) you (?:be )?(?:currently )?{_GO} (?:to )?{_MOVE_TO}|(?:can|will) you {_MOVE_TO})"
_NOT_THERE = rf"if you(?: are|'re) (?:currently )?not (?:currently |already )?"
_IF_NOT = re.compile(rf"(?:additionally )?(?:if not (?:please explain|is relocation possible|{_WOULD})|{_NOT_THERE}(?P<live>{_LIVE}) {_WOULD})")
_MUST_MOVE = re.compile(rf"(?:(?:do|would|will) you (?:require|need)|do you (?:need|require) any) (?:a )?relocation(?: (?:assistance|support))?(?:{_WHEN}| to work (?:at|for) _co_)?")
_WOULD_MOVE = re.compile(rf"(?:{_NOT_THERE}{_LIVE} )?{_WOULD}")
_GATE = re.compile(r"(?i)\b(?:offices?|on[- ]?sites?|in[- ]?person|hybrid|commut\w+|relocat\w+|hubs?|headquarters|HQ|located|based|living|live|resid(?:e|ing)|local|come in)\b")
_COMES = re.compile(r"\b(?:offices?|onsite|inperson|hybrid|hubs?|hq|headquarters|workplace|worksite|come|coming|report|reporting|attend|attending|commute|commuting)\b|_at\d+_|\blocation\b")
_ELSEWHERE = re.compile(r"\b(?:relocat\w+|moving|move|remote\w*|elsewhere|outside|none|other|not|don't|won't|can't|cannot|isn't|unable|unwilling|would consider|prefer)\b")


@dataclass
class _Sentence:
    """One that is known: what it says of their home, and of an office."""
    read: _Read
    asks: bool                       # a yes answers it
    live: str = ""                   # the part about where they live
    comes: str = ""                  # the rest, when it is about coming in
    refers: bool = False             # "this schedule": another sentence says which


_compiled = lru_cache(maxsize=None)(re.compile)          # at the first question: it takes most of a second


def _known(read: _Read, ways, asks: bool) -> _Sentence | None:
    text, words = read.text, read.text.split()
    if len(words) > 70 or any(n > 7 for n in Counter(words).values()):
        return None                              # nobody asks like that, and the patterns are long
    if not (m := next(filter(None, (w._is(_compiled(p), text) for p in ways)), None)):
        return None
    if re.search(r"\bcommut\w+ from\b|\b(?:get|go|going|come|coming) out of\b", text):
        return None
    live = [(name, s) for name, s in m.groupdict().items() if name.startswith("live") and s]
    if len(live) > 1:
        return None
    live = live[0] if live else None
    span = m.span(live[0]) if live else (0, 0)
    rest = f"{text[:span[0]]} {text[span[1]:]}".strip()
    comes = rest if not live or _COMES.search(rest) or "_days_" in rest or m.groupdict().get("too") else ""
    return _Sentence(read, asks, live[1] if live else "", comes, not _COMES.search(comes) if comes else False)


# ── near or not ──────────────────────────────────────────────────────────────

_ENGLISH = ("US", "CA", "GB", "IE", "AU", "NZ")
_BOROUGHS = {"brooklyn", "queens", "bronx", "the bronx", "staten island", "manhattan"}
# Other places that go by one of `_ALSO`'s names.
_NAMESAKES = {"san francisco": (("tampa", "FL"), ("green bay", "WI"), ("houston", "TX"))}


class _Person:
    """Where they live, and how far from there a town is."""

    def __init__(self, home: dict, about: dict):
        self.home, self.code = home, home["code"]
        said = places.key(home["city"])
        mine = [t for t in places._country(self.code).towns.get(said, ()) if home["region"] in (None, t[0])] if said and self.code else []
        self.town = mine[0] if len(mine) == 1 or mine and home["region"] else None
        # "New York City" is "New York" here
        self.name = _ALSO[said][0] if said in _ALSO and self.town and places._country(self.code).regions.get(_ALSO[said][1].lower()) == self.town[0] else said
        self.jobs, self.strange, self.names = _jobs(about.get("place") or "", self.code)

    def _at(self, spot: Spot) -> list:
        """Each town of their country that it may be; none when it may be one abroad."""
        all_of = places._country(self.code).towns.get(spot.name, ())
        if spot.called and self.town and spot.region != self.town[0] and (spot.called == self.name or places._country(self.code).regions.get(spot.called) == self.town[0]):
            return []                            # "LA", to somebody in Louisiana
        region = spot.region or next((j.region for j in self.jobs if j.name == spot.name and j.region), None)
        if not region and spot.name not in self.names:
            region = self._beside(all_of)
        if region == "?" or not region and (spot.name in self.names or len(w._towns().get(spot.name, ())) > 1 and not (self.code == "US" and spot.name in w._US_CITIES)):
            return []
        fits = [t for t in all_of if region in (None, t[0])]
        return fits[:1] if not region and self.code == "US" and spot.name in w._US_CITIES and self.name != spot.name else fits

    def _beside(self, towns) -> str | None:
        """"Our Plano office", for a job in Dallas, TX: the Plano in that state."""
        states = {j.region for j in self.jobs}
        state = next(iter(states), None) if len(states) == 1 else None
        return state if any(t[0] == state for t in towns) else None

    def far(self, spot: Spot) -> tuple[float, float] | None:
        """The least and the most miles that a town may be away. None when nothing says."""
        if not self.town:
            return None
        if fits := self._at(spot):
            away = [places._miles(self.town, t) for t in fits]
            return min(away), max(away)
        if spot.called or spot.region or self.code not in _ENGLISH:
            return None                          # elsewhere, towns have other names in English
        anywhere = [places._miles(self.town, t) for c in w._towns().get(spot.name, ()) for t in places._country(c).towns.get(spot.name, ())]
        return (min(anywhere), _NOWHERE) if anywhere else None

    def reaches(self, spot: Spot, miles: float) -> bool:
        if spot.area and (here := [j for j in self.jobs if not j.area and self._apart(j, spot) <= _OFFICE_AREA]):
            return all(self.reaches(j, miles) for j in here)
        away = self.far(spot)
        return away is not None and away[1] + (_OFFICE_AREA if spot.area else 0) <= miles

    def _apart(self, one: Spot, other: Spot) -> float:
        a, b = self._at(one), self._at(other)
        return places._miles(a[0], b[0]) if len(a) == len(b) == 1 else 9999.0

    def lives_in(self, spot: Spot) -> bool | None:
        away = self.far(spot)
        if away is None or spot.name == self.name and spot.region in (None, self.town[0]) and away[1]:
            return None
        if spot.name == "new york" and away[1] <= _AREA_MILES and self.home["city"].strip().casefold() != spot.called == "manhattan":
            return None
        if spot.name == "new york" and self.name in _BOROUGHS and away[1] <= _AREA_MILES:
            return True
        if spot.area and any((a := self.far(Spot(name, region and places._country("US").regions[region.lower()]))) and a[1] <= _AREA_MILES
                             for name, region in ((spot.name, None), *spot.also) if region or not spot.also):
            return True
        if spot.area and away[1] <= _AREA_MILES or spot.name == self.name and away[1] == 0:
            return True
        if spot.area and spot.also and any((a := self.far(Spot(n, places._country("US").regions[r.lower()]))) is None or a[0] <= _FAR_MILES for n, r in _NAMESAKES.get(spot.name, ())):
            return None
        return False if away[0] > _FAR_MILES and self.sure(spot) else None

    def sure(self, spot: Spot) -> bool:
        """Is it surely that town, and not what people there call some part of their own
        ("the Triangle", "Newcastle", "Midtown")?"""
        return bool(spot.region or spot.called or spot.name in {j.name for j in self.jobs} or self.code == "US" and spot.name in w._US_CITIES)


def knows(home: dict) -> bool:
    """Whether we know where their town is, so that a distance can be measured from it."""
    return bool(_Person(home, {"company": "", "place": ""}).town)


@lru_cache(maxsize=64)
def _jobs(place: str, code: str) -> tuple[tuple[Spot, ...], bool, frozenset]:
    """The towns of that country where this job is, whether it is anywhere else too, or
    somewhere that can't be read, and the names of those."""
    out, strange, names, area = [], False, set(), bool(re.search(r"(?i)\b(?:area|metro\w*|greater|region)\b", place))
    regions = places._country(code).regions
    for parts in w._spots(place):
        region = next((regions[p.lower()] for p in parts[1:] if p.lower() in regions), None)
        name = parts[0].removeprefix("greater ") if parts[0] else ""
        also = _ALSO.get(name) if code == "US" and len(parts) == 1 else None
        if also:
            name, region = also[0], regions[also[1].lower()]
        towns = [t for t in places._country(code).towns.get(name, ()) if region in (None, t[0])]
        if not towns or not (also or w._country_of_one(parts) == code):
            if not (len(parts) == 1 and places.country_code(parts[0]) == code):
                strange = True
                names.add(name)
        elif region or len(towns) == 1 or name in w._US_CITIES and code == "US":
            out.append(Spot(name, region or towns[0][0], area))
        else:
            strange = True
            names.add(name)
    return tuple(out), strange, frozenset(names)


# ── what it asks for ─────────────────────────────────────────────────────────

@dataclass
class _Needs:
    """Whether all that the sentences ask for holds, and which of their answers says so."""
    holds: bool = True
    office: bool = False             # the office answer was needed for it
    far: bool = False                # it only asks whether they live somewhere, and that is clearly far away
    why: str = ""

    def fail(self, why: str, far: bool = False):
        self.far = far if self.holds else self.far and far
        self.holds, self.why = False, self.why or why


_TOO_FAR, _NOT_SETTLED = "the office isn't clearly within the distance you gave", "where you live doesn't settle this one"
_NO_OFFICE = "nothing says clearly where the office is"


def _towns_in(part: str, read: _Read) -> list:
    return [read.towns[int(n)] for n in re.findall(r"_at(\d+)_", part)]


_FULL = re.compile(rf"\b(?:onsite|in office|inperson) (?:{_JOB}|schedule|model|policy|arrangement|environment|setting|basis)\b")
_IS_ONSITE = re.compile(rf"(?<!you )\b(?:{_JOB}|this|it|we|is|are|be) (?:.* )?(?:onsite|in office|inperson|in the office)\b")
_HEAD = re.compile(r"\b(?:hq|headquarters|corporate|main|central)\b")


def _whole_week(s: _Sentence) -> bool:
    """"This role is onsite": every day, whatever "hybrid" is said of beside it."""
    return not s.read.days and "hybrid" not in s.comes and bool(_FULL.search(s.comes) or _IS_ONSITE.search(s.comes) and not re.match(r"(?:are|can|could|will|would|do) you\b|i\b", s.comes))


def _weigh(said: list[_Sentence], who: _Person, office: dict | None, named=()) -> _Needs:
    """Does everything these sentences name hold for them? `named`: the towns that "there"
    and "the office" mean, when they don't say; else those that another of them names, and
    else where the job is."""
    out = _Needs()
    reach, most = int((office or {}).get("miles") or 0), int((office or {}).get("days") or 0)
    named = list(named) or [t for s in said for t in _towns_in(s.read.text, s.read)]
    days = [n for s in said for n in s.read.days]

    def place(part: str, read: _Read) -> list:
        """The lists of towns it is about, every one of which has to hold."""
        if got := _towns_in(part, read) or named:
            return got
        every = re.search(r"\b(?:offices|hubs|locations)\b", part) and not re.search(r"\b(?:one|any) of\b", part)
        # A head office may be in the other town, or in one that isn't named at all.
        if not who.jobs or _HEAD.search(part) and (who.strange or max(days, default=0) < _HYBRID_DAYS):
            return []
        return [(list(who.jobs), "and" if every or _HEAD.search(part) else "or")]

    def one_of(words: str, part: str, lists: list) -> list:
        return [(towns, how or "or") for towns, how in lists] if re.search(rf"\b(?:{words})\b", part) else lists

    def near(lists, fits) -> bool:
        return bool(lists) and all((any if how == "or" or len(towns) == 1 else all)(map(fits, towns)) for towns, how in lists)

    for s in said:
        if s.live:
            own, lists = (one_of(r"any of|one of|either", s.live, lists) for lists in (_towns_in(s.live, s.read), place(s.live, s.read)))
            if "_miles_" in s.live:
                least = min(s.read.miles)
                if not near(lists, lambda t: (a := who.far(t)) is not None and a[1] + _ACROSS <= least):
                    out.fail("it asks for a distance that is close to yours, or further",
                             bool(own) and all((a := who.far(t)) and a[0] - _ACROSS > max(_FAR_MILES, least) and who.sure(t) for towns, _ in own for t in towns))
            elif re.search(rf"\b(?:commut\w+|distance|proximity|near|close|nearby|locally)\b|\blocal to {_OFFICE}$", s.live) and not re.search(rf"\blocal to {_AT}$", s.live):
                out.office = True
                least = reach if re.search(r"\b(?:commut\w+|distance)\b", s.live) else min(reach, _NEARBY)
                if not near(lists, lambda t: who.reaches(t, least)):
                    out.fail(_TOO_FAR if lists else _NO_OFFICE)
            elif own:
                states = places._country(who.code).regions
                if any(t.name in states and not t.region and not t.area and (who.lives_in(t) is not True or states[t.name] != who.town[0]) for towns, _ in own for t in towns):
                    out.fail(_NOT_SETTLED)       # "New York" may be the state
                elif not near(own, lambda t: who.lives_in(t) is True):
                    out.fail(_NOT_SETTLED, all(who.lives_in(t) is False for towns, _ in own for t in towns))
            else:                                # "Do you live in this area?"
                around = bool(re.search(r"\b(?:area|local)\b", s.live))
                if not near(lists, lambda t: who.lives_in(replace(t, area=t.area or around)) is True):
                    out.fail(_NOT_SETTLED)
        if s.comes:
            out.office = True
            lists = one_of(r"one of|either", s.comes, place(s.comes, s.read))           # "any of our offices" is all of them
            if not near(lists, lambda t: who.reaches(t, reach)):
                out.fail(_NO_OFFICE if not lists else _TOO_FAR)
    coming = [s for s in said if s.comes]
    if not coming:
        return out
    where = {tuple(sorted(t.name for towns, _ in _towns_in(s.comes, s.read) for t in towns)) for s in said if s.read.days} - {()}
    if len(where) > 1 or any(len(s.read.days) > 1 and min(s.read.days) < _EVERY_DAY or len(s.read.home) > 1 for s in said):
        out.fail("it asks for days in more than one way")       # two here and two there are four
    home = [n for s in said for n in s.read.home]
    hybrid = any("hybrid" in s.comes for s in coming) and not any(map(_whole_week, coming))
    need = max(days) if days else _EVERY_DAY - min(home) if home else _HYBRID_DAYS if hybrid else _EVERY_DAY
    if need > most:
        out.fail("it asks for more days in the office than you said")
    return out


# ── its choices ──────────────────────────────────────────────────────────────

def _fits(option: str, who: _Person, office, company: str, beside=(), only_theirs: bool = False, lives: bool = False) -> bool | None:
    """Is this choice true of somebody who can come in? None when that can't be told.
    `lives`: a choice that is a town says that they live there."""
    r = _read(option, who.code, company)
    if _BARE_YES.fullmatch(r.text):
        return None if only_theirs and r.text == "yes" else True
    if re.match(r"no\b", r.text) or r.moves or _ELSEWHERE.search(r.text) or w._is(w._UNSURE, r.text, w._CHOICE) or w._is(w._DECLINES, r.text, w._CHOICE):
        return False
    text = re.sub(r"^yes ", "", r.text)
    if not (s := _known(_Read(text, r.towns, r.days, r.home, r.miles), _OPTION, True)):
        return None
    named = [t for b in beside for t in _towns_in(b.read.text, b.read)]
    if s.refers and not beside and not s.live or s.comes and _whole_week(s) and not _weigh([s], who, office, named).holds:
        return None
    if lives and s.comes.startswith("_at"):
        s.live = f"live in {s.comes}"
        s.comes = "" if not re.search(rf"\b{_HERE}\b|_days_", s.comes) else re.sub(_AT, "", s.comes)
    if _weigh([*beside, s], who, office).holds:
        return True
    return False if s.read.towns and all((a := who.far(t)) and a[0] > _FAR_MILES for towns, _ in s.read.towns for t in towns) else None


def _pick(options, fits) -> str:
    """The one choice that is true, where each of the others is known not to be."""
    if len(options) > _MOST_CHOICES or any(len(o) > w._CHOICE or o == w._TOO_LONG for o in options):
        return ""
    got = [fits(o) for o in options]
    return options[got.index(True)] if got.count(True) == 1 and None not in got else ""


_NO_CHOICE = "none of its choices says just that"


def _plain_no(options, company) -> str:
    read = [w._norm(o, company) for o in options]
    return options[read.index("no")] if sorted(r for r in read if not w._is(w._UNSURE, r)) == ["no", "yes"] else ""


# ── the answer ───────────────────────────────────────────────────────────────

def settle(item: dict, facts: dict, about: dict) -> w.Match | None:
    """What they have said to this question, or None when it isn't about this."""
    label, company = item["label"], about.get("company") or ""
    if not _GATE.search(label):
        return None
    home, office = facts.get("home"), facts.get("office")
    code = (home or {}).get("code") or "US"

    def read(text):
        parts = [s for part in w._SPLIT.split(w._said(text)) for s in ([part] if re.match(r"(?i)\W*(?:additionally,? )?if\b", part) else _JOINED.split(part))]
        return [(s, _read(s, code, company)) for s in parts if w._ANYTHING.search(s)]
    asks, hint = read(label), read(item["hint"])
    asks, hint = ([(s, r) for s, r in part if not _NOTHING.fullmatch(r.text)] for part in (asks, hint))
    moving = [(s, r) for s, r in asks if w._is(_MUST_MOVE, r.text) or w._is(_WOULD_MOVE, r.text)]
    if moving and len([s for s, _ in asks if "?" in s]) < 2 and ("?" in moving[0][0] or len(asks) == 1):
        return _about_moving(item, moving[0][1], [r for _, r in asks + hint if r is not moving[0][1]], home, facts, about)
    return _about_coming(item, asks, hint, home, office, about)


def of_this_job(label: str) -> bool:
    """Is the answer about where one job is, without the question naming the place?"""
    asked = {"label": label, "hint": "", "kind": "text", "options": []}
    return bool(settle(asked, {}, {})) and not _read(label, "US", "").towns


def _about_coming(item, asks, hint, home, office, about) -> w.Match | None:
    company, options = about.get("company") or "", item["options"]
    later = [r for _, r in asks if w._is(_IF_NOT, r.text)]
    which = [r for _, r in asks if re.fullmatch(r"if so which (?:office )?(?:location|office)(?: would you prefer)?|where (?:are|do) you (?:currently )?(?:based|located|live|reside)", r.text)]
    said: list[_Sentence] = []
    for s, r in asks + hint:
        if r in later or r in which:
            continue
        got = (_known(r, _ASKS, True) if "?" in s or not _known(r, _SAYS, False) else None) or ("?" not in s and _known(r, _SAYS, False)) or None
        if not got:
            return None
        said.append(got)
    if not said or not any(s.live or s.comes and not s.refers for s in said):
        return None                              # "Are you comfortable with this schedule?", and nothing says which
    asked = [s for s in said if s.asks]
    if not asked and (not options or {w._norm(o, company) for o in options} & {"yes", "no"}):
        return None
    place_only = not any(s.comes or re.search(r"\b(?:commut\w+|proximity|distance|near|close)\b", s.live) and "_miles_" not in s.live for s in said)
    fact = "home" if place_only else "office"
    if not home or not place_only and not office:
        return w.Match(fact, why="empty")
    who = _Person(home, about)
    if not who.town:
        return w.Match(fact, why="we can't find your town on our map")
    unseen = [s for s in said if re.search(r"\bfollowing\b", s.live) and not _towns_in(s.live, s.read)]          # its choices are the list
    got = _weigh([s for s in said if s not in unseen], who, office)
    for r in later:                              # "If you are not local, would you relocate?": not asked of somebody who is
        if (m := w._is(_IF_NOT, r.text)) and m["live"] and not _weigh([_Sentence(r, False, m["live"])], who, office, [t for s in said for t in _towns_in(s.read.text, s.read)]).holds:
            got.fail("it also asks whether you'd move")
    if unseen and not options:
        got.fail(_NOT_SETTLED)
    # Confirming something is the "office" answer's to do alone (form_answers._SAID_ONCE).
    fact = "office" if got.office or office and any(re.search(rf"\b{_SAY}\b", s.read.text) for s in said) else "home"
    if not got.holds:
        alone = len(said) == 1 and not later and not which and place_only and not said[0].read.moves and not hint
        if got.far and alone:
            no = "No" if not options else _plain_no(options, company)
            return w.Match("home", no) if no else w.Match("home", why=_NO_CHOICE)
        return w.Match(fact, why=got.why)
    if not options:
        return w.Match(fact, why="it wants to know which one too") if which else w.Match(fact, "Yes")
    answer = _pick(options, lambda o: _fits(o, who, office, company, [s for s in said if s not in unseen], bool(unseen) or not asked, all(s.live and not s.comes for s in said)))
    return w.Match(fact, answer) if answer else w.Match(fact, why=_NO_CHOICE)


def _about_moving(item, q, beside, home, facts, about) -> w.Match | None:
    """Would they need to move, or would they, for a job they can already come to?"""
    company, office = about.get("company") or "", facts.get("office")
    if not home or not (office or facts.get("move") == "no") or not (who := _Person(home, about)).town:
        return None
    said = [_known(r, _SAYS, False) for r in beside]
    if None in said:
        return None
    lists = [t for r in (q, *beside) for t in r.towns] or ([(list(who.jobs), "or")] if who.jobs else [])
    reach = int((office or {}).get("miles") or 0)
    near = bool(office and lists) and not who.strange and all(who.reaches(t, reach) for towns, _ in lists for t in towns)
    if any(s.live and not _weigh([replace(s, comes="")], who, office, lists).holds for s in said):
        return None                              # "You must live in Dallas": then they might have to
    if w._is(_MUST_MOVE, q.text):
        at_home = not lists and not who.strange and facts.get("move") == "no" and re.search(r"(?i)\bremote\b", about.get("place") or "") and not said
        if near or at_home:
            answer = _pick(item["options"], lambda o: _says_no_move(o, company)) if item["options"] else "No"
            return w.Match("office" if near else "move", answer) if answer else None
        return None
    if near and item["options"]:
        answer = _pick(item["options"], lambda o: _already(o, who, office, company, lists))
        return w.Match("office", answer) if answer else None
    return None


def _says_no_move(option: str, company: str) -> bool | None:
    r = w._norm(option, company)
    if w._is(r"no(?: i)?(?: (?:do|will) not (?:require|need) relocation(?: assistance| support)?)?", r):
        return True
    return False if re.match(r"yes\b", r) else None


def _already(option: str, who: _Person, office, company: str, named) -> bool | None:
    """Does this choice say that they live there already?"""
    r = _read(option, who.code, company)
    if r.text == "n a" or r.text in ("yes", "no"):
        return r.text == "n a"
    text = re.sub(r"^(?:no|n a|not applicable) ", "", r.text)
    if (s := _known(_Read(text, r.towns, r.days, r.home, r.miles), _OPTION[2:3], True)) and s.live and not s.comes:
        return True if _weigh([s], who, office, named).holds else None
    return False if re.match(r"(?:yes|no) ", r.text) or _ELSEWHERE.search(r.text) else None
