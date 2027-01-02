"""Is a posting's location within a search pass's radius?

LinkedIn and Indeed answer that themselves: they are given a city and a
distance. The career-ops Map takes a country and nothing finer, so for its
postings (pipeline.career_ops_map) the question is answered here, from a table
of towns and their coordinates shipped beside this module.

`places.tsv.gz` is made by `build()` from GeoNames data (https://www.geonames.org,
CC BY 4.0) as the geonamescache package distributes it: every town of 500 or
more people in the US and Canada, and of 15,000 or more elsewhere. The package
itself is 35 MB, too much to install for this one question. Three kinds of line:

    C <country> <name>                          a country, by each name it goes by
    S <country> <region> <postal code> <name>   a US state or Canadian province
    P <country> <region> <name> <lat> <lon>     a town, largest first within a name

A leaf: stdlib only, and nothing is read until a location is asked about."""

import gzip
import math
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).with_name("places.tsv.gz")

# The answers `Centre.judge` gives.
NEAR = "near"          # within the radius, or named by the pass itself
FAR = "far"            # somewhere else
IN_STATE = "in-state"  # the pass's own state, at a town this table does not know
UNKNOWN = "unknown"    # says no place, or none that can be read

_EARTH_MILES = 3958.8
_WORDS = {"saint": "st", "sainte": "ste", "fort": "ft", "mount": "mt"}
# A postal code on the end of a region ("FL 32724-2039", "ON M5V 2T6").
_POSTCODE = re.compile(r"(?:\s+\d[\d ]*|\s+[a-z]\d[a-z]\s?\d[a-z]\d)$")

_PARTS = re.compile(r"[,;/|()\-\u2013\u2014]")
_AREA = re.compile(r"^(?:(?:north|south|east|west|central|downtown|midtown|greater|metro)\s+)+")


def key(text: str) -> str:
    """A place name as it is compared: no accents, case, punctuation or leading
    "the", and one spelling of Saint, Fort and Mount."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = re.sub(r"[.'’`]", "", text)
    words = re.sub(r"[^\w]+", " ", text).split()
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    return " ".join(_WORDS.get(w, w) for w in words)


@lru_cache(maxsize=1)
def _lines() -> tuple:
    with gzip.open(DATA, "rt", encoding="utf-8") as f:
        return tuple(line.rstrip("\n").split("\t") for line in f if not line.startswith("#"))


@lru_cache(maxsize=1)
def _countries() -> dict:
    """Every name a country goes by, keyed, to its two-letter code."""
    return {key(line[2]): line[1] for line in _lines() if line[0] == "C"}


def country_code(name: str) -> str | None:
    """The ISO code for a country's name, a common short form ("USA", "UK"), or
    the code itself; None when it names no country."""
    text = key(name)
    if len(text) == 2 and text.upper() in _countries().values():
        return text.upper()
    return _countries().get(text)


def country_name(code: str) -> str:
    """The first name listed for a code, which is the one career-ops reads."""
    return next(line[2] for line in _lines() if line[0] == "C" and line[1] == code)


def spellings(region: str, country: str) -> tuple[set[str], set[str]]:
    """Every way the table writes a region and its country, beside the ones given:
    ({"TX", "Texas"}, {"USA", "United States", ...})."""
    code, regions, countries = country_code(country), {region}, {country}
    for line in _lines():
        if code and line[0] == "S" and line[1] == code and key(region) in (key(line[3]), key(line[4])):
            regions.update(line[3:5])
        elif code and line[0] == "C" and line[1] == code:
            countries.add(line[2])
    return regions, countries


def town_name(town: str, region: str, country: str) -> str:
    """How the table writes that town ("st louis" -> "St. Louis"), or as given when it
    isn't there. Form searches know New York City as New York."""
    code = country_code(country)
    regions = {line[2] for line in _lines() if line[0] == "S" and line[1] == code and key(region) in (key(line[3]), key(line[4]))}
    if code == "US" and "NY" in regions and key(town) == "new york city":
        return "New York"
    return next((line[3] for line in _lines() if line[0] == "P" and line[1] == code and line[2] in regions and key(line[3]) == key(town)), town)


@dataclass
class _Country:
    regions: dict = field(default_factory=dict)   # "tx" / "texas" -> region
    towns: dict = field(default_factory=dict)     # "dallas" -> [(region, lat, lon), ...]
    names: frozenset = frozenset()                # what the country itself is called


@lru_cache(maxsize=8)
def _country(code: str) -> _Country:
    out = _Country(names=frozenset(k for k, v in _countries().items() if v == code))
    for line in _lines():
        if line[1] != code:
            continue
        if line[0] == "S":
            out.regions[key(line[3])] = out.regions[key(line[4])] = line[2]
        elif line[0] == "P":
            out.towns.setdefault(key(line[3]), []).append(
                (line[2], float(line[4]), float(line[5])))
    return out


@dataclass(frozen=True)
class _Read:
    """What one location string says: its region, and the towns it may be."""
    region: str | None = None
    towns: tuple = ()
    foreign: bool = False
    national: bool = False    # names the country and nothing in it


def _split_region(token: str, regions: dict) -> tuple[str, str | None]:
    """("granbury", "TX") from "granbury tx"; ("", "TX") from "tx" or "texas"."""
    token = _POSTCODE.sub("", token)
    if token in regions:
        return "", regions[token]
    words = token.split()
    for n in (1, 2):                      # "tx", then "new york"
        tail = " ".join(words[-n:])
        if len(words) > n and tail in regions:
            return " ".join(words[:-n]), regions[tail]
    return token, None


def _read(text: str, code: str) -> _Read:
    here = _country(code)
    tokens = [t for t in (key(part) for part in (text or "").split(",")) if t]
    national = False
    kept = []
    for token in tokens:
        bare = _POSTCODE.sub("", token)
        # A region first: "Georgia" and "CA" are also a country and its code.
        if bare not in here.regions and bare in here.names:
            national = True
            continue
        if bare not in here.regions and bare not in here.towns and bare in _countries():
            return _Read(foreign=True)
        kept.append(token)
    region = None
    # The region is the last token that is one: "New York, New York".
    for i in range(len(kept) - 1, -1, -1):
        town, region = _split_region(kept[i], here.regions)
        if region is not None:
            kept[i:] = [town] if town else []
            break
    # The whole name first ("Winston-Salem", "North Richland Hills"), then its
    # parts ("Medical Center-Houston", "North Austin"). An address ends with its
    # town, so the last one wins.
    # A part that is only a state is not a town: "Smalltown, New York".
    whole = [_POSTCODE.sub("", token) for token in reversed(kept)]
    parts = [_split_region(_AREA.sub("", key(part)), here.regions)[0]
             for part in reversed(_PARTS.split(text or ""))]
    for name in (*whole, *parts):
        found = here.towns.get(name, [])
        if region is not None:
            found = [t for t in found if t[0] == region]
        if found:
            return _Read(region=region, towns=tuple(found))
    return _Read(region=region, national=national and region is None and not kept)


def _miles(a: tuple, b: tuple) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[1], a[2], b[1], b[2]))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * _EARTH_MILES * math.asin(math.sqrt(h))


@dataclass(frozen=True)
class Centre:
    """Where one search pass looks: a town and a radius, a state, or a country."""
    code: str
    miles: float
    town: tuple | None = None
    region: str | None = None
    named: re.Pattern | None = None

    @property
    def placed(self) -> bool:
        """False when the pass's own location could not be read, so only a
        posting that repeats its words can count as near."""
        return self.town is not None or self.region is not None or self.named is None

    def judge(self, location: str) -> str:
        """NEAR, FAR, IN_STATE or UNKNOWN for one location string.

        A town name several states share, with no state beside it, is near when
        any of them is: the posting itself is read before it is evaluated, so a
        doubtful one costs a fetch and a wrong FAR costs the job."""
        read = _read(location, self.code)
        if read.foreign:
            return FAR
        if self.named is None:                       # the whole country
            return NEAR if read.towns or read.region or read.national else UNKNOWN
        if self.town is None and self.region:        # a whole state
            if read.region:
                return NEAR if read.region == self.region else FAR
            if read.towns:
                return NEAR if any(t[0] == self.region for t in read.towns) else FAR
        elif self.town is not None and read.towns:
            return NEAR if any(_miles(self.town, t) <= self.miles for t in read.towns) else FAR
        if read.region and self.region and read.region != self.region:
            return FAR
        if self.named.search(key(location)):         # "Greater Dallas Area"
            return NEAR
        return IN_STATE if read.region and self.region else UNKNOWN


def centre(location: str, code: str, miles: float) -> Centre:
    """The Centre for a pass's `location`: "Dallas, TX", "Texas" or
    "United States". The largest town wins a name with no state beside it, and
    "Dallas-Fort Worth" is measured from the first town it names."""
    read = _read(location, code)
    if read.national or not key(location):
        return Centre(code, miles)
    first, _, rest = location.partition(",")
    if key(first) not in _country(code).towns:
        for piece in re.split(r"[-/&]", first):
            again = _read(f"{piece},{rest}", code)
            if again.towns:
                read, first = again, piece
                break
    town = read.towns[0] if read.towns else None
    first = key(first)
    return Centre(code, miles, town=town, region=read.region or (town[0] if town else None),
                  named=re.compile(rf"\b{re.escape(first)}\b"))


# ── Making the table ─────────────────────────────────────────────────────────
# Not run by the pipeline. To refresh it, unpack a geonamescache wheel and call
# build(<its geonamescache/data folder>).

_CANADA = {  # GeoNames numbers the provinces: number -> (postal code, name)
    "01": ("AB", "Alberta"), "02": ("BC", "British Columbia"), "03": ("MB", "Manitoba"),
    "04": ("NB", "New Brunswick"), "05": ("NL", "Newfoundland and Labrador"),
    "07": ("NS", "Nova Scotia"), "08": ("ON", "Ontario"), "09": ("PE", "Prince Edward Island"),
    "10": ("QC", "Quebec"), "11": ("SK", "Saskatchewan"), "12": ("YT", "Yukon"),
    "13": ("NT", "Northwest Territories"), "14": ("NU", "Nunavut"),
}
_ALSO_CALLED = {  # beside the GeoNames name, which is listed first
    "US": ("USA", "United States of America", "U.S.", "America"),
    "GB": ("UK", "Great Britain", "England", "Scotland", "Wales", "Northern Ireland"),
    "AE": ("UAE",), "CZ": ("Czech Republic",), "TR": ("Türkiye",), "NL": ("Netherlands",),
    "KR": ("Korea",),
}
_TOWN_ALIASES = {("US", "NY", "New York City"): "New York",
                 ("CA", "10", "Québec"): "Quebec City"}


def build(data_dir: Path) -> None:
    import json

    def load(name):
        return json.loads((Path(data_dir) / f"{name}.json").read_text(encoding="utf-8"))

    lines = ["# Towns and coordinates from GeoNames (https://www.geonames.org), CC BY 4.0.",
             "# Made by pipeline/places.py build(); do not edit."]
    for code, c in sorted(load("countries").items()):
        for name in (c["name"], *_ALSO_CALLED.get(code, ())):
            lines.append(f"C\t{code}\t{name}")
    for code, s in sorted(load("us_states").items()):
        lines.append(f"S\tUS\t{code}\t{code}\t{s['name']}")
    for number, (code, name) in sorted(_CANADA.items()):
        lines.append(f"S\tCA\t{number}\t{code}\t{name}")
    towns = []
    for c in load("cities500").values():
        code, region, name = c["countrycode"], c["admin1code"], c["name"]
        if code not in ("US", "CA") and c["population"] < 15000:
            continue
        for n in filter(None, (name, _TOWN_ALIASES.get((code, region, name)))):
            towns.append((code, n, -c["population"], region, c["latitude"], c["longitude"]))
    for code, name, _, region, lat, lon in sorted(towns):
        lines.append(f"P\t{code}\t{region}\t{name}\t{lat:.2f}\t{lon:.2f}")
    DATA.write_bytes(gzip.compress("\n".join(lines).encode("utf-8") + b"\n", 9, mtime=0))
