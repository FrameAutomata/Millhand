"""Which country a posting's place is in, and whether it is one the person searches.

"Remote" on a job board doesn't say for whom: the employer's own page may say "Remote,
Canada". Only what is certain counts here, since a job left out by mistake is never seen:
"London" may be in several countries, "Vernon, CA" is in California and "APAC" is a town in
Uganda. Measured on the 5,431 places that 44,000 real postings name."""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from pipeline import kit_files, places, search_config, wordings
from pipeline.remote_signal import search_passes
from pipeline.work_location import work_location_from_notes

MOST = 300              # characters: a longer list of places isn't read, as its end may name another

_REMOTE_DASH = re.compile(r"(?<=\bremote)-(?!friendly\b)|-(?=remote\b)", re.I)      # "US-Remote"

# Cities that need nothing beside them. Places.tsv.gz has every US and Canadian village and the
# towns abroad, so any other name it has alone may be a word or a part of a city here:
# "Friendly", "Metro", "SoHo", "Federal".
_WELL_KNOWN = {name: code for code, names in {
    "US": """atlanta,austin,baltimore,boston,chicago,cincinnati,dallas,denver,detroit,fort worth,honolulu,houston,indianapolis,kansas city,\
las vegas,los angeles,miami,milwaukee,minneapolis,nashville,new orleans,new york city,oklahoma city,omaha,philadelphia,phoenix,pittsburgh,\
sacramento,salt lake city,san antonio,san diego,san francisco,seattle,tampa,tucson""",
    "CA": "calgary,edmonton,montreal,ottawa,winnipeg",
    "IN": "ahmedabad,bangalore,bengaluru,chennai,gurgaon,gurugram,kolkata,mumbai,navi mumbai,new delhi,noida,pune",
    "IL": "haifa,herzliya,tel aviv", "JP": "kyoto,osaka,tokyo", "CN": "beijing,guangzhou,shanghai,shenzhen", "KR": "seoul",
    "BR": "brasilia,curitiba,rio de janeiro,sao paulo", "MX": "mexico city,monterrey", "AR": "buenos aires", "AE": "abu dhabi,dubai",
    "DE": "munich", "CH": "lausanne,zurich", "SE": "stockholm", "FI": "helsinki,tampere", "DK": "copenhagen", "HU": "budapest",
    "RO": "bucharest", "PL": "krakow,wroclaw", "UA": "kyiv", "EE": "tallinn", "LT": "vilnius", "IS": "reykjavik", "CY": "nicosia",
    "TR": "istanbul", "ZA": "cape town,johannesburg", "KE": "nairobi", "SA": "riyadh", "TH": "bangkok", "ID": "jakarta",
    "VN": "hanoi,ho chi minh city"}.items() for name in names.split(",")}
# And those that are only certain beside a code which is also a state's: "Toronto, CA".
_BESIDE = {**_WELL_KNOWN, "toronto": "CA", "vancouver": "CA", "delhi": "IN", "stuttgart": "DE", "berlin": "DE", "jerusalem": "IL"}
_BIG = {**dict.fromkeys(wordings._US_CITIES, "US"), **_BESIDE}
_TOWNS_TOO = frozenset("angola,grenada,jamaica,jersey,lebanon,palestine".split(","))        # of the United States, by that name alone
_ONE_LAND = dict.fromkeys(("PR", "GU", "VI", "AS", "MP"), "US")       # who may work in one may in the other

_APART = re.compile(r"(?i)[/&;|\u00b7\u2022\n]|\b(?:or|and)\b")       # "Canada or Austin" is two places, and "UK - Leeds" one
# What stands for more than the countries named beside it. Alone in a list, "Remote" may be for anywhere.
_ALONE = re.compile(r"(?i)\b(?:remote\w*|anywhere|distributed|flexible|multiple|various|several)\b")
_MORE = re.compile(r"(?i)\b(?:world ?wide|global(?:ly)?|north america|\d+ (?:more|others?))\b")
_US = re.compile(r"\b(?:USA?\b|U\.S\.)(?!\W*(?:hours|shifts?|time|night))|\b(?i:bay area|silicon valley|nyc|(?:east|west) coast)\b")
_A_REGION = re.compile(r"(?i)\b(?:world\w*|anywhere|global\w*|international\w*|europe\w*|eu|eea|emea|apac|asia|africa|amer|americas?|latam|middle east|nordics?|oceania)\b")


def spots(text: str):
    """Each place it names, in its parts. A country alone says where those beside it are:
    "Remote - US (Ohio)" is one place, and so is "UK - North"."""
    for one in re.split(r"[;|\u2022\n]", _REMOTE_DASH.sub(" - ", text)):
        found = wordings._spots(one)
        lands = [s for s in found if len(s) == 1 and places.country_code(s[0]) and s[0].lower() not in regions()]
        yield from [s + lands[0] for s in found if s != lands[0]] if len(lands) == 1 and len(found) > 1 else found


@lru_cache(maxsize=1)
def regions() -> dict:
    return {**places._country("CA").regions, **places._country("US").regions}


def country_of(parts: list[str]) -> str | None:
    """The country of one place ("Austin", "TX"), or None when that isn't certain."""
    names = [p.lower() for p in parts]
    if len(names) == 1:
        if len(names[0]) < 4 and names[0] not in ("us", "usa", "uk", "uae") or names[0] in _TOWNS_TOO:
            return None                          # "NA" is no more Namibia than "WA" is a town in Ghana
        code = wordings._country_of_one(parts) or _WELL_KNOWN.get(names[0])
    elif code := wordings._country_of_one(parts):
        if any(_BIG.get(n, code) != code for n in names):
            return None                          # "Canada - Houston" is more likely two places
        beside = [n for n in names if not (len(n) == 2 and n in regions() and places.country_code(n) == code)]
        said = [n for n in beside if places.country_code(n) == code or n in places._country(code).regions]
        if beside != names and not said and not any(_BESIDE.get(n) == code for n in beside):
            return None
    return _ONE_LAND.get(code, code)


@lru_cache(maxsize=4096)
def named(place: str) -> tuple[str, ...]:
    """The countries of every place it names, or () when it names none, one of them isn't
    certain, or it may be open in others too."""
    if len(place or "") > MOST or _MORE.search(place or ""):
        return ()
    codes = []
    for one in _APART.split(place or ""):
        found = [country_of(parts) for parts in spots(one)]
        if None in found or not found and _ALONE.search(one):
            return ()
        codes += found
    return () if "US" not in codes and _US.search(place or "") else tuple(dict.fromkeys(codes))


def elsewhere(place: str, searched) -> str:
    """The countries this place is in, in words, when it is certain that none of them is
    one of those `searched`, or ""."""
    codes = named(place)
    if not codes or not searched or set(codes) & set(searched):
        return ""
    return ", ".join(map(places.country_name, codes[:3])) + (" and others" if len(codes) > 3 else "")


def searched(cfg: dict) -> frozenset[str]:
    """The countries the search config looks in. Empty when a pass may look in any, or in
    one that can't be told, as nothing is certain to be elsewhere then. Setup gives a place
    it doesn't know the country "USA", so a town named alone counts wherever there is one."""
    return _searched(json.dumps([[p.get("country_indeed"), p.get("location")] for p in search_passes(cfg)], default=str))


@lru_cache(maxsize=8)
def _searched(passes: str) -> frozenset[str]:
    out: set[str] = set()
    for country, where in json.loads(passes):
        code, at = places.country_code(str(country or "")), named(str(where or ""))
        if country and not code or not at and (not country or _A_REGION.search(str(where or ""))):
            return frozenset()
        town = places.key(str(where or ""))
        out |= {*at, *([_ONE_LAND.get(code, code)] if code else []), *(() if at else wordings._towns().get(town, ()))}
        out |= {_BESIDE[town]} if not at and town in _BESIDE else set()
    return frozenset(out)


# ── whom a posting is open to, by its text ───────────────────────────────────

ANYONE = "*"
_WHO = re.compile(r"\b(?:remote(?:ly)?|based|locat\w+|resid\w+|liv(?:e|es|ing)|candidates?|applicants?|anywhere|work(?:ing)? (?:from|in)|"
                  r"hir(?:e|es|ing)|open|eligible|countr\w+)\b", re.I)
# In a sentence about pay, permits, hours or whom they'd work with, a country says nothing of who may have the job...
_NOT_WHO = re.compile(r"\b(?:salar\w+|pay|paid|compensation|range|wages?|benefits?|insurance|visas?|authori[sz]\w*|sponsor\w*|h-?1b|hours|time ?zones?|"
                      r"shifts?|travel\w*|clients?|customers?|stakeholders?|teams?|offices?|headquarter\w*|laws?|regulations?|export\w*|gaap|privacy|"
                      r"polic\w+|compan(?:y|ies)|colleagues?|partners?)\b", re.I)
# ...unless it is said of the people: "You'll need to be based in North America and available during the team's core hours".
_THEY = re.compile(r"\b(?:(based(?! on)|located|resid(?:e|es|ing)|liv(?:e|ing) in|work(?:ing)? (?:from|in)|executed|performed)|candidates?|applicants?|"
                   r"hir(?:e|es|ing)|open to|someone|anyone)\b|\blocations?(?: options?)?(?: in\b|:)", re.I)
_PERSON = re.compile(r"\b(?:candidates?|applicants?|you|someone|anyone|people|person|role|position|job|hir(?:e|es|ing)|open to|locations?)\b", re.I)
_AFTER = re.compile(r"(?:[- ]based)?(?:\W+\w+){0,3}?\W+(?:candidates?|applicants?)\b", re.I)       # "US-based or international candidates"
_HOURS = re.compile(r"\W*(?:(?:working|business)\W+)?(?:hours|shifts?)\b", re.I)
_LEGAL = re.compile(r"\b(?:laws?|act|ordinance|rights|notice|federal|immigration|export|citizens?|privacy|qualified applicants|review)\b", re.I)
# What every posting of an employer says, wherever the job is.
_NOTICE = re.compile(r"e-verify|know your rights|\bbased roles only|\boffices only|\broles are typically open|\breasonable accommodation|\bplease review the following", re.I)
_A_NAME = re.compile(r"\bWork Anywhere\b|\bis Work from Anywhere\b|\b(?i:work from anywhere)(?= (?:company|policy|culture|employer)\b)")
_ANYWHERE = re.compile(r"""\binternational\ (?:candidates?|applicants?)\b
    | \blocation(?:\ is)?[ -](?:flexible|agnostic)\b(?!\ (?:to|within|in|across)\b) | \b(?:remote(?:[ ,(]+|\ \W\ )(?:worldwide|global(?:ly)?)|global(?:ly)?\ remote)\W*$
    | \b(?:from|work|live|located|based|reside|hire|candidates?|applicants?)\W+(?:\w+\W+){0,2}?
      (?:(?:in|from)\ any\ (?:country|location)\b|wherever\ you\b|anywhere\b(?!\W+(?:in|within|across|on|near|throughout|for\ (?:up|the))\b))""", re.I | re.X)
_GLOBALLY = re.compile(r"\banywhere (?:in the world|on earth)\b|\b(?:anyone|candidates?|applica(?:nts?|tions?)|hir(?:e|es|ing)|open to)\b(?:\W+\w+){0,3}?\W+"
                       r"(?:around|across|all over) the (?:world|globe)\b|\banyone in the world can apply\b|\b(?:hir(?:e|es|ing)|candidates?|applicants?|remote(?:ly)?|open to|can be \w+)\b(?:\W+\w+){0,6}?\W+globally\b"
                       r"(?!\W+(?:distributed|dispersed|diverse|recogni\w+|known|renowned))", re.I)
_WIDER = {**dict.fromkeys(("US", "CA"), "north america|the americas|amer"), "MX": "north america|latin america|latam|the americas|amer",
          **dict.fromkeys("BR AR CL CO PE UY CR".split(), "south america|latin america|latam|the americas"),
          **dict.fromkeys("GB IE FR DE ES PT IT NL BE LU AT CH DK SE NO FI IS PL CZ SK HU RO BG GR HR SI EE LV LT CY MT UA RS".split(), "europe|eu|eea|emea"),
          **dict.fromkeys("IN AU NZ SG JP KR TH VN ID MY PH TW HK CN".split(), "asia|apac"), **dict.fromkeys("AE SA IL ZA KE NG EG TR".split(), "emea")}
_SHORT = {"U.S.": "US", "U.S.A.": "US", "US": "US", "USA": "US", "U.K.": "GB", "UK": "GB", "UAE": "AE"}       # in capitals: "us" is no country


@lru_cache(maxsize=1)
def _names() -> tuple[dict, dict, re.Pattern]:
    """({what a text calls a country or a part of the world: the countries}, {a big city:
    its country}, what finds them)."""
    out: dict[str, set] = {}
    for kind, code, name, *_ in places._lines():
        if kind == "C" and len(name) > 3:
            out.setdefault(name.lower(), set()).add(_ONE_LAND.get(code, code))
    for code, words in _WIDER.items():
        for word in words.split("|"):
            out.setdefault(word, set()).add(code)
    out["worldwide"] = {ANYONE}
    towns = {**_BIG, "london": "GB"}             # which a place's own name leaves open
    long = "|".join(re.escape(n) for n in sorted({*out, *towns}, key=len, reverse=True))
    return out, towns, re.compile(rf"(?<!\w)(?:(?i:{long})|{'|'.join(re.escape(n) for n in sorted(_SHORT, key=len, reverse=True))})(?!\w)")


def _of_people(before: str, after: str, town: bool, legal: bool) -> bool:
    """Is the place between these two parts of a sentence where the people they want are?
    One about the law (`legal`) says it only of a country they have to live in."""
    for they in reversed(list(_THEY.finditer(before))) if not _HOURS.match(after) else ():
        between = re.sub(r"\boffices?\b", "", before[they.end():]) if town and they[1] else before[they.end():]      # "based in one of our offices: Austin"
        if len(between.split()) > 8 or _NOT_WHO.search(between) or re.search(r"(?i)\boutside\b|[:;]", between):
            return False
        whose = re.split(r"[,;:()\u2013\u2014]| - |\b(?:and|but)\b", before[:they.start()])[-1]
        if (they[1] or town) and _NOT_WHO.search(whose):
            return False
        person = _PERSON.search(whose + they[0]) or not whose.strip(" -*\u2022")       # "- Based in Berlin or London"
        if (person or not town) and not (legal and (town or not they[1] or not person)):
            return True
    said = _AFTER.match(after)
    return bool(said) and not town and not legal and not _NOT_WHO.search(said[0])


@lru_cache(maxsize=256)
def offers(text: str) -> frozenset[str]:
    """The countries whose people a posting's text seems to offer the job to, whatever its
    place says, or ANYONE. "We're considering candidates in the US or Canada" stands in
    postings whose place is Canada. Any doubt is a yes."""
    called, towns, find = _names()
    out: set[str] = set()
    for line in re.split(r"(?<=[a-z)][.!?])\s+|\n+", text or ""):
        if _NOTICE.search(line):
            continue
        line = _A_NAME.sub("", line)
        plain, legal = _WHO.search(line) and not _NOT_WHO.search(line), _LEGAL.search(line)
        if _ANYWHERE.search(line) or _GLOBALLY.search(line) and not _NOT_WHO.search(line):
            out.add(ANYONE)
        for m in find.finditer(line):
            name = m[0].lower()
            codes = {_SHORT[m[0]]} if m[0] in _SHORT else called.get(name)
            if codes and codes <= out or not codes and towns[name] in out:
                continue
            if plain and codes or name != "worldwide" and _of_people(line[max(0, m.start() - 160):m.start()], line[m.end():m.end() + 80], not codes, bool(legal)):
                out |= codes or {towns[name]}
    return frozenset(out)


def open_to(offered, searched) -> bool:
    """Is a job whose text `offers` it to these open to people in one of those countries?"""
    return ANYONE in offered or bool(set(offered) & set(searched))


# ── the roles on the board ───────────────────────────────────────────────────

_kept: dict[Path, tuple] = {}            # a kit's answer, by its file: the board asks for all of them on every load


def of_kits(career_ops: Path) -> dict[str, tuple[str, tuple]]:
    """{kit key: (where the employer's own posting says the job is, the countries its text
    offers it to)}, for each role whose own posting is known (employer_posting.py)."""
    out = {}
    for path in (career_ops / kit_files.KITS_DIR).glob(f"*/{kit_files.EMPLOYER_JSON}"):
        try:
            at = path.stat()
            stamp = at.st_mtime_ns, at.st_size
            if (kept := _kept.get(path)) is None or kept[0] != stamp:
                raw = json.loads(path.read_text(encoding="utf-8"))
                kept = _kept[path] = stamp, str(raw.get("place") or "") if raw.get("status") == "confirmed" else "", str(raw.get("offers") or "").split()
        except (OSError, ValueError, AttributeError):
            continue
        if kept[1]:
            out[path.parent.name] = kept[1:]
    return out


def mark(career_ops: Path, rows: list[dict]) -> None:
    """Set `area` on each row whose employer's own posting is for another country than the
    person searches, as the tracker reader does for a job that needs them on site too far
    away. What was found is kept and this is asked at each read, so a wider search brings
    the role back. A row whose evaluation names a place at home is left as it is."""
    known = of_kits(career_ops)
    if not known or not (home := searched(search_config.load_search_config(root=search_config.ROOT))):
        return
    for row in rows:
        if row.get("area") or not row.get("posting_url"):
            continue
        place, offered = known.get(kit_files.kit_key(row["posting_url"], row.get("role") or ""), ("", ()))
        if (away := elsewhere(place, home)) and not open_to(offered, home):
            at = work_location_from_notes(row.get("notes"))
            said = ", ".join(filter(None, (at.metro, at.state if at.state not in at.metro else "")))
            if not set(named(said)) & home:
                row["area"] = away
