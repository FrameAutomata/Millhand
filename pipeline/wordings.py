"""Which of a form's questions the person's usual answers settle, and the answer as that
form takes it. Code only; nothing here reads or writes a file.

A fact answers a question only when the WHOLE sentence is one of the patterns below, any
other sentence beside it is one known to change nothing (or, for pay, says how to write it),
and the choice it takes says just that. One word more ("spouse", "affiliates", "and able to travel") and the question is the
person's, with what they said shown beside it. Add a pattern only for a sentence somebody
has read on a real form.

Labels, help texts and choices are written by strangers, so every pattern is held to a
length (`_is`), and every list in one that may repeat holds single words, a few times over."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

from pipeline import places
from pipeline._batch_common import has_non_latin_letter, name_form

# What the person says about working in the country they live in: for any employer; yes, but
# they will need a sponsor later; or they need one now.
ANY, LATER, NEEDS = "any", "later", "needs"
DECLINE = "decline"
NEGOTIABLE = "Negotiable"
_LABEL, _SENTENCE, _CHOICE, _CV = 1000, 300, 200, 200_000        # the most of each that is read


@dataclass(frozen=True)
class Match:
    fact: str
    answer: str = ""             # as this form takes it, or "": about this fact, and theirs to answer
    why: str = ""


# ── one spelling for a sentence ──────────────────────────────────────────────

_SPLIT = re.compile(r"(?<=[?!])\W{0,5}\s(?=\S)|(?<=\.)\s(?=[A-Z])")
_IF_YES = re.compile(r"if (?:yes|so) (?:please )?(?:provide|describe|explain|specify|give|list|share|tell|who|when|what|which|how)"
                     r"(?: (?:us|me|your|the|a|an|any|more|further|additional|brief|details?|information|explanation|below|above|here|in"
                     r"|few|words|sentences|type|kind|visa|status|expiration|dates?|of|and|or|for|who|what|when|did|do|were|was|is|it"
                     r"|you|report|to|role|position|title|job|manager|name|team|department|office|long|reason|leaving|need|require"
                     r"|employment|work|worked)){0,12}")
_VISAS = frozenset("""h1b h1 1b h b tn e3 e 3 o1 o 1 l1 l f1 f j1 j opt cpt green card visa visas status petition etc or and other
    sponsorship employment based immigration case""".split())
_CITIZEN = "you are a citizen you have a visa etc"


def _plain(text) -> str:
    text = str(text or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u200b", "").replace("\xa0", " ")
    text = re.sub(r"\bU\.\s?S\b\.?(?:\s?A\b\.?)?", "US", text)
    return re.sub(r"\s+", " ", re.sub(r"\bUnite States\b", "United States", text)).strip()


def _drop_aside(m: re.Match) -> str:
    """Nothing, for a bracket that only gives examples of visas: "(e.g., H-1B, TN)"."""
    inner = re.sub(r"[^a-z0-9]+", " ", m[1].casefold()).strip()
    said = re.sub(r"^(?:e ?g|i ?e|such as|for example) ", "", inner)
    example = said != inner and inner[0] != "i" or said.endswith(" etc")         # "(i.e. a green card)" says what is meant
    return " " if example and (said == _CITIZEN or set(said.split()) <= _VISAS) else m[0]


def _said(text) -> str:
    return re.sub(r"\(([^()]{1,120})\)", _drop_aside, _plain(text))


_PARTS_OF_UK = {"england", "scotland", "wales", "northern ireland", "great britain", "gb"}


@lru_cache(maxsize=1)
def _countries() -> tuple[re.Pattern, dict]:
    parts = _PARTS_OF_UK | {"georgia", "america"}                    # a state's name too, or part of a longer one
    codes = {k: v for k, v in places._countries().items() if len(k) > 3 and k not in parts} | {"usa": "US", "uk": "GB"}
    names = "|".join(re.escape(k) for k in sorted(codes, key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?<!new )(?<!northern )(?:the )?({names})(?!\w)"), codes


# The letters no accent comes off.
_LETTERS = str.maketrans({"\u00f8": "o", "\u00d8": "O", "\u00e6": "ae", "\u00c6": "Ae", "\u0153": "oe", "\u0152": "Oe", "\u0142": "l",
                          "\u0141": "L", "\u0111": "d", "\u0110": "D", "\u00f0": "d", "\u00d0": "D", "\u00fe": "th", "\u00de": "Th",
                          "\u0131": "i", "\u00df": "ss"})


def _bare(text: str) -> str:
    """Without accents, or the marks nobody sees (a soft hyphen)."""
    return text if text.isascii() else "".join(c for c in unicodedata.normalize("NFKD", name_form(text).translate(_LETTERS))
                   if c.isascii() or not unicodedata.combining(c) and unicodedata.category(c) != "Cf")


def _fold(text: str) -> str:
    return _bare(text).casefold()


def _no_suffix(name: str) -> str:
    return re.sub(r"(?i)(?<![, ])[, ]{1,3}(?:inc|l\.?l\.?[cp]|l\.?p|pllc|ltd|limited|corp|corporation|co|company|p\.?a|plc|gmbh|a\.?g"
                  r"|s\.?a|n\.?v|b\.?v|pty)\.?$", "", name)


@lru_cache(maxsize=16)
def _called(company: str) -> re.Pattern:
    """The employer's name, as a sentence may write it."""
    whole = _bare(_plain(company))[:_CHOICE].strip()
    return re.compile(rf"(?i)(?<!\w)(?:{re.escape(whole)}|{re.escape(_no_suffix(whole) or whole)})(?!\w)" if whole else r"(?!)")


def _norm(text, company="") -> str:
    """Lower case, no accents or punctuation, the employer as _co_ and each country as _US_.
    A name needs a capital: with "Scale" hiring, "at scale" isn't the employer."""
    t = _called(company or "").sub(lambda m: m[0] if m[0].islower() and not company.islower() else " _co_ ", _bare(_said(text)))
    names, codes = _countries()
    t = names.sub(lambda m: f" _{codes[m[1]]}_ ", re.sub(r"\bUS\b", "USA", t).casefold())          # and "us" stays the pronoun
    t = re.sub(r"(?<![a-z0-9])'(?!s\b)|'(?![a-z])", " ", t)          # quotes, not apostrophes
    return re.sub(r"\s+", " ", re.sub(r"[^\w'$\u20ac\u00a3\u00a5\u20b9%<>=\u2264\u2265]+", " ", t)).strip()


def _is(pattern, text: str, most: int = _SENTENCE):
    return re.fullmatch(pattern, text) if len(text) <= most else None


# ── the sentences ────────────────────────────────────────────────────────────

_ROLE = r"(?:role|job|position|opportunity)"
_JOBS = (rf"(?:this country|the country (?:(?:where|in which) (?:(?:this|the) {_ROLE}|the job you're applying for) is (?:based|located)"
         rf"|(?:in|for|to) which you (?:are applying|applied|have applied)(?: (?:for|to|in))?(?: a position)?"
         rf"|(?:where )?you are applying(?: (?:to|for|in))?|of this {_ROLE}))")
_THERE = (rf"in (?:_(?P<c>[A-Z]{{2}})_|(?P<job>{_JOBS}|this location|the stated location of this {_ROLE}"
          rf"|the location associated with this job posting)"
          r"|(?P<own>the country (?:(?:where|in which) )?you (?:currently )?(?:reside|live)(?: in)?))")
_F = (r"(?:in the (?:near |foreseeable )?future|ever|at any (?:point|time)(?: in the future)?"
      r"|within the next \d{1,3} (?:months|years)|later)")
_WHEN = rf"(?:(?:either )?(?:now|currently)(?: or (?:will you )?{_F})?|{_F})"
_KIND = r"(?: (?:any|a|an|type|form|kind|of|visa|employer|employment|company|immigration|work|authori[sz]ation|_co_ 's)){0,4}"
_GET = r"(?:obtain|maintain|extend|retain|continue)"
_WORK = (r"(?:in order )?to (?:legally |lawfully )?(?:work|continue working|continue to work|be employed)(?: legally"
         r"| lawfully)?(?: (?:for|at) _co_)?")
_FOR = (r"(?: for (?:(?:an? )?(?:employment |work |immigration )?(?:visa status|visa|authori[sz]ation|authori[sz]ation status)"
        r"|employment|(?P<here>a visa to remain in your current location)))?"
        rf"(?: to {_GET}(?:(?: or)? {_GET}){{0,3}} (?:your )?(?:work |employment )?authori[sz]ation(?: status)?)?(?: {_WORK})?")
_SPONSOR = re.compile(rf"(?:do|will|would) you(?: (?P<w1>{_WHEN}))? (?:require"
                      rf"|need)(?:{_KIND} sponsorship(?: or other employer assistance)?"
                      rf"| _co_ to commence sponsor an immigration case in order to employ you)(?: "
                      rf"(?P<w2>{_WHEN}))?{_FOR}(?: {_THERE})?(?: (?P<w3>{_WHEN}))?")
_LAW = r"(?:currently|presently|legally|lawfully)"
_OKAY = (rf"(?:are your?(?: {_LAW}){{0,2}} (?:work )?(?:authori[sz]ed|eligible|allowed|permitted"
         rf"|entitled) to(?: {_LAW})? work(?: {_LAW})?"
         rf"|do you(?: {_LAW}){{0,2}} have (?:the )?(?:legal )?(?:right|authori[sz]ation|permission) to(?: {_LAW})? work"
         rf"|can you (?:legally|lawfully) work)")
_RIGHT = re.compile(rf"{_OKAY}(?: {_THERE}(?P<us> for (?:_co_|our company))?)?(?: (?P<free>for any employer"
                    rf"|without (?:any )?restrictions?))?")
_WITHOUT = re.compile(rf"(?:{_OKAY}|are you able to work"
                      rf"|can you work)(?: {_THERE})? without(?: (?:needing|requiring|the need for|need for))?"
                      rf"{_KIND} sponsorship(?: (?P<w1>{_WHEN}))?")

_AS = r"(?:(?:an? )?(?:(?:full|part) time )?(?:employee|contractor|consultant|intern|temp|temporary worker))"
_EVER = r"(?:ever|previously|formerly|in the past|before)"
_BEFORE = re.compile(
    rf"(?:have you(?: {_EVER}){{0,2}} (?:been employed|worked|been {_AS})(?: at or consulted)?|were you(?: {_EVER})? employed"
    rf"|are you (?:currently|{_EVER}) employed"
    rf"|(?:do|are) you currently or have you(?: {_EVER})? worked) (?:at|for|by|of) _co_(?: {_EVER})?(?: for any length of time"
    rf"| in any capacity| as {_AS}(?:(?: or)? {_AS}){{0,4}})?"
    rf"|are you (?:an? )?(?:current or former|former or current|former|current) (?:{_AS} (?:of|at) _co_|_co_ {_AS})")
_NOW_AT = re.compile(r"(?:(?:who|what) is |please provide |(?:what is|please provide) the name of )?(?:your )?"
                     r"(?P<when>current|present|most recent|current or (?:most recent|last|previous)"
                     r"|most recent or current) (?P<what>company|employer|job title|title|employer name|company name)")
_ADULT = re.compile(r"(?:at the time of (?:your )?application )?are you (?:at least )?18(?: years?(?: of age| old)?)?(?: (?:or"
                    r"|and) (?:older|above|over))?")

_LIVE = r"(?:live|reside|living|residing|located|based)"
_NOW = r"(?:(?:currently|presently|primarily|physically) )?"
_DO = rf"(?:do you {_NOW}(?:live|reside)|are you {_NOW}(?:located|based|living|residing))"
_PLEASE = r"please (?:confirm|provide|list|choose|select|enter|state|indicate)"
_ZIP = r"(?:zip code postal code|(?:zip postal|postal zip|zip|postal|zip code postal) code|zip code postal|zip)"
_STATE = r"(?P<s>_US_ state or canadian province|state or canadian province|_US_ state|state or province|state province|state|province)"
_ME = [(re.compile(p), what) for p, what in (
    (r"(?:street )?address line 1|street(?: address)?", "street"),
    (rf"(?:(?:what is |what's |please provide )?(?:your )?{_ZIP}"
     rf"|(?:what is|please provide) the {_ZIP} of your primary residence)", "zip"),
    (r"(?:current )?city(?: of residence)?", "city"),
    (rf"(?:current )?{_STATE}(?: of residence)?|(?:if applicable )?(?:in )?(?:which"
     rf"|what) {_STATE.replace('<s>', '<s2>')} {_DO}(?: in)?", "state"),
    (rf"(?:in )?(?:which|what) country {_DO}(?: in)?|{_PLEASE} (?:the|your) country (?:in which|where) you (?:are )?{_NOW}{_LIVE}"
     r"|(?:what is |please select )?(?:your )?(?:current )?country of residence(?: from the list below)?", "country"),
    (rf"{_PLEASE} the city and state you {_NOW}(?:reside|live)(?: in)?|if located in _US_ in what city and state do you reside"
     rf"|where {_DO}(?: city state)?", "city state"),
    (rf"where {_DO} city state country", "city state country"),
    (r"(?:what is )?(?:your )?(?:current )?(?:mailing|home) address", "address"),
    (r"(?:what is )?(?:your )?(?:current )?time ?zone"
     r"|(?:which|what) time ?zone (?:do you live in|are you (?:currently )?(?:(?:located|based) )?in)", "zone"),
)]
_IN = re.compile(rf"(?:{_DO}|are you (?P<resident>a resident)) (?:in|within|of) (?:either )?(?:the state of )?(?P<x>.+)")
_HAVE = re.compile(r"do you have an? (?:physical|home|residential) address in one of the following (?:states|countries"
                   r"|provinces|locations) (?P<x>.+)")
_OR_MOVE = re.compile(rf"are you {_NOW}(?:located|based|living) in or (?:willing|open|able|willing and able) to relocat(?:e"
                      rf"|ing) to (?P<x>.+)")
_OPEN_TO = re.compile(r"this role is open to candidates (?:located|based|living) in (?P<x>.+)")
_ONE_OF_THESE = re.compile(rf"are you {_NOW}(?:living|located|based) in(?P<work> and planning to work from)? one of these (?:countries"
                           rf"|states|locations)")
_FROM = re.compile(r"(?:from )?where (?:do|will) you (?:intend|plan|expect) to (?:work|be working|be based)(?: from)?")
_MOVE = re.compile(rf"(?:are|would) you (?:be )?(?:willing|open|able|willing and able) to relocat(?:e|ing|ion)(?: for this {_ROLE})?")
_PAY = re.compile(r"(?:(?:(?:what (?:is|are)|please provide) )?your )?(?:(?:desired|expected|target)(?: (?:annual|base|yearly|gross)){0,2}"
                  r" (?:salary|compensation|pay)(?: range| overall compensation package)?"
                  rf"|(?:(?:annual|base|gross) ){{0,2}}(?:salary|compensation|pay)(?: range)? (?:expectations?"
                  rf"|requirements?))(?: for this {_ROLE})?(?P<how>(?: [\w'$]+){{1,20}})?"
                  r"|what (?:salary|compensation|pay)(?: range)? are you (?:expecting|looking for|seeking)")
# What may be said of how to write it, one part after another: "(annual)", "in USD", "numbers only, no commas".
_MARKS = r"(?:special characters|commas|(?:currency )?symbols)"
_HOW = re.compile(r"(?:(?:and|or) )?(?:(?P<year>annual|annually|yearly|(?:per|a) year)|(?P<kind>gross|base)|(?P<usd>(?:in )?usd|\$)"
                  r"|(?P<local>in local currency)|(?P<number>(?:please )?(?:(?:enter|provide|use) )?(?:(?:just|only) )?(?:(?:in|as) )?"
                  r"(?:(?:a|an|the) )?(?:(?:numeric|numerical|number) (?:format|value)|numbers?|numeric|numerical|digits|amount|figure|value)"
                  rf"(?: only)?|(?:without|no) {_MARKS}(?: (?:and|or) {_MARKS}){{0,2}}))(?: |$)")
_MONEY = r"(?:usd?|cad?|aud?|nzd?|gbp|eur|chf|inr|rs|jpy|sgd|hkd|sek|nok|dkk|pln|czk|mxn|brl|ils|zar)"
_PER_YEAR = re.compile(rf"(?:{_MONEY} ?)?[$\u20ac\u00a3\u00a5\u20b9]? ?(?P<n>\d[\d,.]*)(?P<k> ?k)?(?: ?{_MONEY}| ?\u20ac)?"
                       r"(?: ?(?:a|per|/) ?(?:year|yr|annum)| annually| yearly)?")
_NOTICE = re.compile(r"(?:what is |how long is )?(?:your )?(?:current )?notice period"
                     r"|how much notice do you (?:need|have) to give(?: your (?:current )?employer)?")
_START = re.compile(rf"(?:if you were offered (?:a|the|this) {_ROLE} )?(?:how (?:soon|quickly)|when) (?:can|could"
                    rf"|would) you (?:be (?:able|available) to )?start(?: work| working)?"
                    r"|(?:what is )?(?:your )?earliest (?:possible )?(?:start date|availability(?: to start)?|available start date)")

_ELSEWHERE = (r"if you intended to apply for employment in another country where we are hiring please return to our careers page and "
              r"apply to the correct country's job post for this role")
# Sentences that may stand beside a question about that fact and change no answer to it.
_BESIDE = {fact: re.compile("|".join(lines)) for fact, lines in {
    "work": (r"please note we (?:are unable to|do not|cannot) (?:offer|provide) (?:visa )?sponsorship for this role",
             r"please note you must (?:reside|legally be able to work) in the country for which you are applying to be considered for "
             r"this position",
             r"we are not currently (?:able to provide|providing) (?:immigration|relocation) support for this role",
             r"(?:note )?upon hire all employees are required to submit proof of legal right to work consistent with applicable law",
             r"_co_ (?:also )?participates in the e verify program",
             r"this is sometimes called sponsorship for an employment based visa status",
             r"if you'll require this employer to commence i e sponsor an immigration or work permit case in order to employ you "
             r"either now or at some point in the future then you should answer yes",
             r"an example of an immigration or work permit case that may require sponsorship now or in the future would be an h 1b or "
             r"other employment based work permit sponsorship",
             r"for clarity please note sponsorship includes any employer supported visa such as h 1b tn e 3 opt or green card "
             r"sponsorship", r"if you are unsure please select unsure",
             _ELSEWHERE),
    "before": (r"this could include but is not limited to a full time employee intern apprentice or contingent worker",
               r"note that providing false or misleading information may result in disqualification from the hiring process"),
    "now": (r"note if you're currently employed at _co_ please submit your application via our internal job board",),
    "home": (r"our team is regionally dispersed", r"location requirement",
             r"please select _US_ state where you currently live and primarily work from",
             r"if you don't see your country in the list please select other",
             r"_co_ typically requires employees to work and reside in the country of their employment",
             r"certain geographies may also have provincial requirements",
             r"this role does require someone to work remotely from _[A-Z]{2}_",
             r"please note you must reside in the country for which you are applying to be considered for this position",
             r"we are not currently providing relocation support for this role", _ELSEWHERE),
    "city state": (r"city state(?: country)?",),              # beside the questions that ask for those alone
    "from": (r"please list city and state(?: ie san francisco ca)?",),
}.items()}

# What a question is about, when no sentence takes it: it is asked with their usual answer
# beside it, and is never the AI's to draft. Never used to answer one.
_AT_HOME = r"(?:located|based|live|living|reside|residing)"
_TOPICS = [(fact, re.compile(p)) for fact, p in (
    ("work", r"\b(?:visa|immigration|employment|requir\w+|need\w*|authori[sz]\w+|without) .{0,80}\bsponsorship\b"
     r"|\bsponsorship .{0,80}\b(?:visa|immigration|employment|requir\w+|needs?|authori[sz]\w+)\b|^(?:\w+ )?sponsorship$"
     r"|\b(?:require|need) (?:[\w']+ ){1,6}to (?:\w+ )?sponsor\b"
     r"|\b(?:authori[sz]ed|eligible|allowed|permitted|entitled|permission|right|authori[sz]ation) to (?:\w+ )?work\b"
     r"(?! (?:laws?|at heights|on (?:high|live)|with (?:children|minors|animals|young|vulnerable|hazardous))\b)"
     r"|\bwork (?:authori[sz]ation|permit|visa|eligibility)\b(?! (?:cases?|applications?|petitions?))|(?<!'s )\bvisa status\b"
     r"|\b(?:need|require|have|hold) an? (?:\w+ )?visa(?= (?:to|in|that|for|now|or|and|if|at|status|sponsor\w*)\b|$)"),
    ("move", r"(?<!office )(?<!employee )\brelocat\w+\b(?! experience)"),
    ("now", r"(?<!'s )\bnotice period\b|\bnotice (?:do|must|would) you\b"),
    ("home", rf"\b(?:are|do) you (?:(?:currently|presently|primarily|physically|now|either|not|willing|able|and|to|be) ){{0,5}}{_AT_HOME}"
     r" (?:in|within|near)\b(?! ambiguity)|\bcommut(?:e|es|ing|able)\b"
     r"|\b(?:country|state|province|city|time ?zone) (?:(?:or|and|of|in|country|state|province|city|region|territory"
     rf"|canadian) ){{0,4}}(?:do|are) you(?: (?:currently|presently|primarily|physically|now)){{0,2}}(?: (?:{_AT_HOME}|in)\b|$)"
     r"|\b(?:country|state|province) of residence\b|^(?:\w+ ){0,2}(?:zip|postal) code(?: \w+)?$|\byour (?:\w+ ){0,3}(?:zip|postal) code\b"
     r"|\b(?:zip|postal) code (?:of|where) (?:\w+ ){0,3}you"),
    ("pay", r"\byour (?:\w+ ){0,4}(?:salary|compensation|pay) (?:\w+ )?(?:expect\w+|require\w+)\b"
     r"|^(?:\w+ ){0,2}(?:salary|compensation|pay) (?:\w+ )?(?:expect\w+|require\w+)(?: (?:for|in|and|or|usd|per|range|do you have)\b.*)?$"
     r"|\b(?:desired|expected|target) (?:\w+ ){0,3}(?:salary|compensation|pay)\b(?! plans?)"
     r"|\bwhat (?:salary|compensation|pay)(?: range)? are you (?:expecting|looking for|seeking)\b"),
    ("start", r"\b(?:when (?:can|could|will|are)|how (?:soon|quickly) (?:can|could|would|will|are)|when would) you (?:\w+ ){0,4}"
     r"(?:start|join|begin|available)\b(?! using)(?= (?:to|from|by|work\w*|with|at|in|on|as|for|if|full|part|this)\b|(?: [\w']+){0,3}$)"
     r"|(?<!'s )\bstart date\b(?! (?:month|year))"
     r"|\bearliest (?:\w+ )?(?:availability|date)\b"),
    ("adult", r"\b18 (?:years? (?:of age|old|or)|or (?:older|over|above)|and (?:older|over|above))\b|\bage of 18\b"
     r"|\b(?:over|under|least) 18(?: years?)?(?= (?:or|and|by|at|when|as)\b|$)|\blegal working age\b"),
    ("privacy", r"\b(?:acknowledge|agree|consent|accept|read|confirm)\b.{0,200}(?<!\ba )(?<!\bany )(?<!\bevery )\bprivacy (?:notice|policy"
     r"|statement)\b|^(?:\w+ ){0,3}(?<!\ba )privacy (?:notice|policy|statement)$"),
)]
_NOT_THEM = re.compile(r"(?:please )?(?:describe|tell us|tell me|explain|share an?|give us|walk us|how (?:do|did|have|would) you"
                       r"|do you have (?:\w+ )?experience|have you|when did|what is your experience)\b")


def topic(label: str) -> str:
    """The fact a question is about, or "" when it isn't about the person's own case."""
    text = _fold(_plain(label))[:_LABEL]
    bare = re.sub(r"\([^()]{1,120}\)", " ", text)             # "Desired salary (must be a number)"
    if _NOT_THEM.match(text) or not (re.search(r"\b(?:you|your|i|my)\b", text) or len(bare.split()) <= 5):
        return ""
    said = [re.sub(r"[^\w']+", " ", t).strip() for t in (text, bare)]
    return next((fact for fact, p in _TOPICS if any(p.search(t) for t in said)), "")


# ── a form's own choices ─────────────────────────────────────────────────────

_OR_LATER = r"(?: now or in the (?:near |foreseeable )?future)"
_NEED = rf"(?:require|need){_KIND} sponsorship{_OR_LATER}?(?: {_WORK})?(?: {_THERE})?"
_SAYS = {                        # a longer choice that says exactly a yes or a no to that fact
    ("sponsor", False): rf"no i (?:do not and will not|will not|do not){_OR_LATER}? {_NEED}",
    ("sponsor", True): rf"yes i (?:will|do){_OR_LATER}? {_NEED}",
    ("later", True): rf"yes i (?:will|(?:do|will){_OR_LATER}) {_NEED}",          # and don't today
    ("right", True): rf"yes i am(?: {_LAW}){{0,2}} (?:authori[sz]ed|eligible) to work {_THERE}",
    ("home", True): rf"yes i (?:live|reside) in (?P<job>the country for which i am applying|{_JOBS})",
    ("before", False): rf"(?:no )?i have (?:never|not)(?: {_EVER})? (?:been employed|worked) (?:at|by|for) _co_(?: before)?",
    ("adult", True): r"yes i am (?:at least )?18(?: years?(?: of age| old)?)?(?: or (?:older|above|over))?",
}
# What a yes to having worked there may say and still be about them and that one employer.
_AS_WHAT = frozenset("""yes i currently current previously previous former formerly have was am been work worked employed at for by of
    _co_ as in the an a or and role capacity position full part time employee contractor consultant intern apprentice temp temporary
    contingent worker vendor""".split())
_FOR_ANYONE = re.compile(rf"(?=.* for any employer)(?:yes )?i am(?: {_LAW}){{0,2}} (?:authori[sz]ed|eligible) to work"
                         rf"(?: for any employer)? {_THERE}(?: for any employer)?")
_UNSURE = re.compile(r"n a|not applicable|(?:i'm |i am )?(?:not sure|unsure)|unknown|i (?:don't|do not) know")
_DECLINES = re.compile(r"(?:i )?(?:(?:do not|don't|would not|wouldn't) (?:wish|want|care|like)"
                       r"|(?:would )?(?:prefer|rather|choose|chose|elect|wish) not|decline)(?: to)?"
                       r"(?: (?:say|answer|disclose|self|identify|specify|state|respond|share|provide|reply|this|the|question"
                       r"|information|my|status)){0,8}")


def a_year(pay: str) -> str:
    """The one amount for a year that this says, in digits ("$95K" is 95000). "" when it
    says a range, an hour's or a month's pay, or anything else."""
    if not (m := _PER_YEAR.fullmatch(_plain(pay)[:_CHOICE].casefold())):
        return ""
    if m["k"]:
        return f"{m['n']}000" if re.fullmatch(r"\d{2,4}", m["n"]) else ""
    n = re.sub(r"[.,]\d\d$", "", m["n"])         # without the cents
    digits = re.sub(r"[,.]", "", n)
    return digits if re.fullmatch(r"\d+|\d{1,3}(?:[,.]\d{2,3})*[,.]\d{3}", n) and 5 <= len(digits) <= 9 else ""


def fact_of(label: str) -> str:
    """The fact a question is about, whether or not its answer can be told."""
    got = match({"label": label, "hint": "", "kind": "text", "options": []}, {}, {})
    return got.fact if got else ""


def _one(options, fits) -> str:
    got = [o for o in options if len(o) <= _CHOICE and fits(o)]
    return got[0] if len(got) == 1 and _TOO_LONG not in options else ""


_TOO_LONG = "(too long to read)"


def _read(options) -> list[str]:
    """A form's choices. One nobody could read in a list stands there as that, and fits nothing."""
    return [str(o) if len(str(o)) <= 2 * _CHOICE else _TOO_LONG for o in options or []]


# ── places ───────────────────────────────────────────────────────────────────

ZONES = {"Eastern": ("eastern et est edt", (4, 5)), "Central": ("central ct cst cdt", (5, 6)),
         "Mountain": ("mountain mt mst mdt", (6, 7)), "Pacific": ("pacific pt pst pdt", (7, 8)),
         "Alaska": ("alaska akt akst akdt", (8, 9)), "Hawaii": ("hawaii aleutian hst hat", (9, 10))}
_ZONE_WORDS = frozenset("time zone standard daylight utc gmt _US_ _CA_".split())
# In the country or not, by who is asking.
_WITHIN = {"US": {"PR", "GU", "VI", "AS", "MP"}, "FR": {"RE", "GP", "MQ", "GF", "YT"}, "CN": {"HK", "MO"}}


def home_of(saved: dict) -> dict:
    """Where they live, with every way of writing their state and their country."""
    saved = {k: str(saved.get(k) or "").strip() for k in ("street", "city", "state", "zip", "country", "zone")}
    code = places.country_code(saved["country"]) or ""
    states, countries = places.spellings(saved["state"], saved["country"])
    others = _PARTS_OF_UK - ({"great britain", "gb"} if places.key(saved["state"]) in ("england", "scotland", "wales") else set())
    return {**saved, "code": code, "region": places._country(code).regions.get(places.key(saved["state"])),
            "states": {places.key(s) for s in states} - {""},
            "countries": ({places.key(c) for c in countries} | {code.lower()}) - others - {""}}


def lives_in(home, name):
    """Is home in this country, state or province? None for any other name, or an unclear one."""
    if m := re.fullmatch(r"_([A-Z]{2})_", name):
        there = m[1] == home["code"]             # "Lebanon", from Lebanon, Tennessee
        return None if home["code"] in _WITHIN.get(m[1], ()) or not there and places.country_code(home["city"]) == m[1] else there
    said = {(code, region) == (home["code"], home["region"]) for code in ("US", "CA")
            if (region := places._country(code).regions.get(name) if len(name) > 2 else None)}
    if code := places.country_code(name):        # "georgia"
        said.add(code == home["code"])
    town = any(t[0] == home["region"] for t in places._country(home["code"]).towns.get(name, ()))
    if said == {True} and (town and places.key(home["city"]) != name or name == "washington") or said == {False} and places.key(home["city"]) == name:
        return None                              # "New York", from Buffalo; "Washington", from Washington, DC
    return said.pop() if len(said) == 1 else None


def _places_in(x: str) -> list[str]:
    """The countries, states and provinces in a list of them, or [] when it holds anything else."""
    names, text = [], x.replace(" or ", " , ").replace(" and ", " , ")
    known = sorted({r for c in ("US", "CA") for r in places._country(c).regions if len(r) > 2} | {"georgia"}, key=len, reverse=True)
    while text := text.strip(" ,"):
        m = re.match(r"_[A-Z]{2}_", text)
        name = m[0] if m else next((k for k in known if re.match(rf"{re.escape(k)}(?!\w)", text)), "")
        if not name:
            return []
        names.append(name)
        text = text[len(name):]
    countries = {n[1:3] for n in names if n[0] == "_"}
    if any(name in places._country(c).regions for c in countries & {"US", "CA"} for name in names):
        return []                                # "the US (California or Texas)" is one place, not three
    for c in (places._country("US"), places._country("CA")):
        if any(c.regions.get(b) in {t[0] for t in c.towns.get(a, ())} for a, b in zip(names, names[1:])):
            return []                            # and "Ontario, California" may be a town
    return names


@lru_cache(maxsize=1)
def _towns() -> dict[str, set]:
    """Every town's name, and the countries that have one."""
    out: dict[str, set] = {}
    for line in places._lines():
        if line[0] == "P":
            out.setdefault(places.key(line[3]), set()).add(line[1])
    return out


_NOWHERE = frozenset("""remote remotely remote-friendly hybrid home based home-based office onsite on-site on site located anywhere
    within in the only select multiple locations location distributed or no not""".split())


def _reads_in(code: str, parts: list[str]) -> bool:
    """Do these parts of one place ("Austin", "TX", "US") all read as places in that country,
    and settle that it is the one? "CA" and "Georgia" are a state and a country, so they
    need a town beside them that only one of the two has. "US, CA" may be two countries, and
    a town nobody has heard of says nothing of whose "WA" it is in."""
    states = {c: places._country(c) for c in ("US", "CA")}
    here, sure, settled, strange, town = states.get(code), False, False, False, ""
    letters = [p for p in parts if re.fullmatch(r"[A-Z]{2}", p)]
    if len(parts) > 1 and places.country_code(parts[0]) and all(p in letters and places.country_code(p) for p in parts[1:]):
        return False
    for part in parts:
        if strange and part in letters and part not in ("US", "UK"):
            return False
        low = part.lower()
        named, both = places.country_code(part), any(low in c.regions for c in states.values())
        if here and low in here.regions:
            if town and not any(t[0] == here.regions[low] for t in here.towns[town]):
                return False
            sure |= not named and not (len(parts) == 1 and any(low in c.towns for c in states.values() if c is not here))
        elif named == code:
            sure |= not both
        elif town and code in _towns().get(part, ()):
            return False                         # two towns: a list of them
        elif code in _towns().get(part, ()):
            town = part
            continue
        elif named or both or part in _towns():
            return False
        else:
            strange = True
            continue
        settled, town = settled or bool(town), ""
    return not town and (sure or not strange and settled)


def _spots(place: str) -> list[list[str]]:
    """Each place a posting names, in its parts, without the words that name none."""
    out = []
    for spot in re.split(r"[;|/\u2022\u00b7():&\n]| - |[\u2013\u2014]|,? (?:or|and) ", _plain(place)[:_LABEL]):
        parts = []
        for part in spot.split(","):         # "ON" is Ontario at the end of one, and a word in "ON SITE"
            each = part.split()
            words = " ".join(w for i, w in enumerate(each, 1)
                             if w.casefold() not in _NOWHERE or i == len(each) and re.fullmatch(r"[A-Z]{2}", w))
            parts += [words if re.fullmatch(r"[A-Z]{2}", words) else places.key(words)] if words else []
        out += [parts] if parts else []
    return out


def _countries_of(place: str) -> set[str] | None:
    """The countries a posting's place names. Empty when it names no place at all
    ("Remote"), None when it names one that can't be settled ("London", "CA")."""
    out = {_country_of_one(parts) for parts in _spots(place)}
    return None if None in out else out


def _country_of_one(parts: list[str]) -> str | None:
    named = {places.country_code(p) for p in parts}
    named |= {c for c in ("US", "CA") for p in parts if p.lower() in places._country(c).regions}
    fits = [c for c in named - {None} if _reads_in(c, parts)]
    return fits[0] if len(fits) == 1 else None


def job_is_in(place: str, code: str) -> bool | None:
    """Is every place this posting names in that country? None when that can't be told."""
    named = _countries_of(place)
    return named == {code} if named else None


def asks_about(questions) -> set[str]:
    """The countries this form's own permission questions name."""
    asked = (_norm(s) for q in questions for s in _SPLIT.split(_said(q["label"])[:_LABEL]))
    return {m["c"] for s in asked for p in (_RIGHT, _WITHOUT, _SPONSOR) if (m := _is(p, s)) and m["c"]}


def country_of(about) -> str | None:
    """The country the job is in: by its place, or, when that names none, by the form's own
    permission questions. "" when nothing says, None when it can't be settled."""
    named = _countries_of(about.get("place") or "")
    if named is not None and not named:
        named = about.get("asks_about") or set()
    return None if named is None or len(named) > 1 else next(iter(named), "")


# ── the answer ───────────────────────────────────────────────────────────────

_ANYTHING = re.compile(r"[\w$\u20ac\u00a3\u00a5\u20b9]")      # "($)" says something too


class _Asked:
    """One question, as it was read."""

    def __init__(self, item, facts, about):
        self.item, self.facts, self.about, self.company = item, facts, about, about.get("company") or ""
        said = [s for s in _SPLIT.split(_said(item["label"])) if _ANYTHING.search(s)]
        wants = [s for s in said if _is(_IF_YES, _norm(s))]          # "If yes, please explain."
        self.details, said = bool(wants), [s for s in said if s not in wants]
        asks = [s for s in said if "?" in s] or said[:1]
        self.q = _norm(asks[0], self.company) if len(asks) == 1 else ""       # "" when it asks two things
        self.beside = [_norm(s, self.company) for s in [*(s for s in said if s is not asks[0]), *_SPLIT.split(_said(item["hint"]))]
                       if _ANYTHING.search(s)] if self.q else []

    def theirs(self, fact, why):
        return Match(fact, why=why)

    def say(self, fact, answer, also=""):
        """This answer, unless something stands beside the question that isn't known to change nothing."""
        if any(not any(k in _BESIDE and _is(_BESIDE[k], s) for k in (fact, also)) for s in self.beside):
            return self.theirs(fact, "it says more than the question")
        return Match(fact, answer) if answer else self.theirs(fact, "none of its choices says just that")

    def country(self, m):
        """The country a sentence means, by what its pattern took: "" when it names none."""
        g, home = m.groupdict(), self.facts.get("home") or {}
        return g.get("c") or (country_of(self.about) or "?" if g.get("job") else home.get("code") if g.get("own") else "")

    def yes_or_no(self, fact, yes, kind="", there="", strict=False):
        if yes and self.details:
            return self.theirs(fact, "it wants details with a yes")
        return self.say(fact, self.choose(yes, kind or fact, there, strict))

    def choose(self, yes, kind, there, strict) -> str:
        """The one choice that says this yes or no and nothing more, of the same country, or
        "". Any choice that is neither a yes nor a no may be the truer one; `strict`, so may
        a longer yes or no."""
        (word, other), options = ("yes", "no") if yes else ("no", "yes"), self.item["options"]
        if not options:
            return word.capitalize()
        read = [_norm(o, self.company) for o in options]
        says = [_is(_SAYS[kind, yes], r, _CHOICE) if (kind, yes) in _SAYS else None for r in read]
        plain = [r == word or bool(m) and self.country(m) in ("", there) for r, m in zip(read, says)]
        for r, fits in zip(read, plain):
            if kind == "before":                 # "Yes, at Hooli, a Globex company" says more than whether they did
                words = set(re.sub(r"\w+ alumni$", "", r).split())
                apart = words <= _AS_WHAT and words & {other, "_co_"} and not re.search(r"\b(?:for|at|by|of) (?!_co_)", r)
            else:
                apart = r == other or re.match(rf"{other}\b", r) and not strict
            if not (fits or apart or _is(_UNSURE, r, _CHOICE) or _is(_DECLINES, r, _CHOICE)):
                return ""
        return options[plain.index(True)] if sum(plain) == 1 else ""


def match(item, facts, about) -> Match | None:
    """What they have said to this question. `about` is {company, place, asks_about}."""
    item = {**item, "label": str(item["label"] or ""), "hint": str(item["hint"] or ""), "options": _read(item["options"])}
    if item["kind"] == "file" or len(item["label"]) > _LABEL:
        return None
    got = _privacy(item, facts, about.get("company") or "")
    if not got and item["kind"] != "choices" and len(item["options"]) != 1 and len(item["hint"]) <= _LABEL:
        asked, each = _Asked(item, facts, about), (_work, _before, _now, _home, _move, _pay, _start, _adult)
        got = next(filter(None, (settle(asked) for settle in each)), None) if asked.q else None
    if not got and (fact := topic(item["label"])):           # saying it once would not settle this one either
        return Match(fact, why="it isn't worded in a way we know")
    return Match(got.fact, why="empty") if got and got.fact not in facts else got


def _work(a) -> Match | None:
    sponsor, without, right = _is(_SPONSOR, a.q), _is(_WITHOUT, a.q), _is(_RIGHT, a.q)
    status, home, choices = a.facts.get("work"), a.facts.get("home"), a.item["options"]
    if not (m := sponsor or without or right) and not (a.q == "work authorization" and choices):
        return None
    if not status or not home:
        return a.theirs("work", "empty")
    g = m.groupdict() if m else {}
    when = " ".join(filter(None, (g.get(w) for w in ("w1", "w2", "w3"))))
    later = re.search(r"future|ever|any|later", when) and not re.search(r"near|within", when)
    needs = {ANY: False, NEEDS: True, LATER: True if later else None}[status]
    if sponsor and g["here"]:
        yes = False if status == ANY else None
    elif sponsor or without:
        yes = needs if sponsor or needs is None else not needs
    else:                                        # one a sponsored job allows may be a yes too
        yes = True if status == ANY or status == LATER and m and not (g["free"] or g["us"]) else None
    if yes is None:
        return a.theirs("work", "your answer there doesn't settle this one")
    there = home["code"]
    if not (g.get("own") or g.get("here")):
        there = g.get("c") or country_of(a.about)
        if not there or there != home["code"]:
            return a.theirs("work", "it is about another country" if there else "nothing says which country the job is in")
    if m is right and status == ANY and (best := _one(choices, lambda o: (f := _FOR_ANYONE.fullmatch(_norm(o, a.company)))
                                                      and a.country(f) == there)):
        return a.say("work", best)               # nothing beside it can be truer
    if m is None or m is right and status == LATER and a.beside:
        return a.theirs("work", "none of its choices says just that")
    kind = "right" if m is right else "without" if not sponsor else "later" if status == LATER else "sponsor"
    return a.yes_or_no("work", yes, kind, there, strict=status == LATER)


_SMALL = frozenset("and of the for n de".split())
_COMMON = _SMALL | frozenset("""an inc llc llp ltd corp co com company group holdings bank consulting health technologies technology
    tech software labs lab systems solutions services service data digital global international media partners capital ventures ai
    cloud open core trading networks studio studios new first""".split())


def _alike(word: str) -> str:
    """One spelling for "Müller" and "Mueller"."""
    return re.sub(r"(?<=[aou])e|(?<=a)a", "", word.casefold())


def _words(text: str) -> list[str]:
    """Its words as they are written, "VandelayHooli" and "V&H" as two."""
    return re.findall(r"[^\W\d_]+|\d+", re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])n(?=[A-Z])", " ", text))


@lru_cache(maxsize=8)
def _names_in(text: str, all_names: bool) -> tuple[list, set, set, set, str]:
    """What a text may hold an employer's name in: its capitalised words in order, those same
    words, every word and every two or three put together, what may be short for a name, and
    each word's first letter. In a list of names every word counts as capitalised."""
    text = _bare(_plain(re.sub(r"-\n", "", text)))
    text += "\n" + re.sub(r"\([^()]{0,60}\)|(?<=\b\w) (?=\w\b)", "", text)          # "Vandelay (Dallas) Hooli", "G L O B E X"
    words = [w for w in _words(text) if w == "N" or w.casefold() not in _SMALL]            # the N of "V&N" is a name's
    tokens = re.findall(r"[^\W_]+", text)
    name = lambda w: all_names or not w[0].islower()
    runs = {_alike(w) for w in words + tokens}
    runs |= {_alike("".join(run[i:i + n])) for run in (words, tokens) for i, w in enumerate(run) if name(w) for n in (2, 3)}
    short = {s for t in tokens if 1 < len(t) < 9 and (all_names or sum(map(str.isupper, t)) > 1
                                                      or t[0].isupper() and (len(t) > 2 or not re.search(r"(?i)[aeiou]", t)))
             for s in (_alike(t), t.casefold())}            # "GloEx" has no ö in it
    short |= {"".join(run).casefold() for i in range(len(words)) for n in (2, 3) if len(run := words[i:i + n]) == n
              and all(len(w) == 1 and name(w) for w in run)}
    said = [_alike(w) for w in _words(text) if name(w) or w.casefold() in _SMALL]
    return said, {_alike(w) for w in words + tokens if name(w)}, runs, short, "".join(w[0] for w in words).casefold()


def _may_name(company: str, text: str, all_names: bool = False) -> bool:
    """Could this text name that company: in part, spelled with other spaces, dots or
    accents, or by initials, on either side? A yes when that can't be told."""
    whole = _no_suffix(_bare(_plain(company)))
    theirs, tokens = [_alike(w) for w in _words(whole)], re.findall(r"[^\W_]+", whole)
    own = {_alike(w) for w in tokens} | {w for w in theirs if len(w) > 4}
    own = own - _COMMON or own
    if len(company) > _CHOICE // 2 or len("".join(own)) < 3 or has_non_latin_letter(company + text):
        return True                              # two letters may be short for anything
    said, names, runs, short, firsts = _names_in(text, all_names)
    joined = _alike("".join(w for w in _words(whole) if w.casefold() not in _SMALL))
    letters = "".join(w[0] for w in theirs if w not in _SMALL)
    own = {w for w in own if len(w) > 1} | {joined} | ({letters} if len(letters) > 2 else set())
    initials = {s for w in tokens if 1 < len(w) < 9 and sum(map(str.isupper, w)) > 1 for s in (_alike(w), w.casefold())}
    initials |= {joined} if len(joined) < 9 else set()
    return bool(own & runs or any(r.startswith(n) for n in own if len(n) > 3 for r in runs)
                or any(r.startswith(n) for n in own if len(n) == 3 for r in names)
                or any(n.startswith(r) and r not in _COMMON and (len(r) > 4 or len(r) > 2 and n[len(r):] in _COMMON)
                       for n in own for r in names)
                or any(_short_for(s, said) or _worn_to(s, names) or len(s) > 2 and s in firsts for s in initials)
                or any(_short_for(s, theirs) or _worn_to(s, own) for s in short))


def _worn_to(short: str, words) -> bool:
    """Is it one of these words with the vowels, and more, left out: "vdly", of "vandelay"?"""
    return len(short) > 2 and not re.search("[aeiou]", short) and any(re.match(".*?".join(short), w) for w in words)


def _short_for(short: str, words: list[str]) -> bool:
    """Is this made of the beginnings of two or more of these words, in a row? "vh" and
    "vanho" are, of "vandelay and hooli"."""
    for i in range(len(words)):
        if not short.startswith(words[i][0]):
            continue
        at, used = {0}, 0                        # how much of `short` the words so far can have spelled
        for word in words[i:i + 8]:
            on = {a + n for a in at for n in range(1, len(word) + 1) if short.startswith(word[:n], a)}
            used += bool(on)
            if used > 1 and len(short) in on:
                return True
            at = on | at if word in _SMALL else on
            if not at:
                break
    return False


def _before(a) -> Match | None:
    if not _is(_BEFORE, a.q):
        return None
    mine = a.facts.get("before") or {}
    cv, also = str(mine.get("cv") or ""), f"{mine.get('also') or ''}\n{(a.facts.get('now') or {}).get('employer') or ''}"
    if not re.search(r"\w", a.company) or not 4 < len(set(re.findall(r"\w\w+", cv[:_CV].casefold()))) or len(cv + also) > _CV:
        return a.theirs("before", "there is no résumé to check it against" if mine else "empty")       # "# Pat Doe" is none
    if _may_name(a.company, cv) or _may_name(a.company, also, all_names=True):
        return a.theirs("before", "something you listed looks like that name")
    return a.yes_or_no("before", False)


def _now(a) -> Match | None:
    now = a.facts.get("now") or {}
    if m := _is(_NOW_AT, a.q):
        if now and not now["still"] and not re.search(r"recent|last|previous", m["when"]):
            return a.theirs("now", "you don't work there now")
        said = now.get("title" if "title" in m["what"] else "employer")
        if a.item["options"] or not said:
            return a.theirs("now", ("it gives choices" if a.item["options"] else "it leaves that out") if now else "empty")
        return a.say("now", said)
    if not _is(_NOTICE, a.q):
        return None
    if not now.get("still") or now.get("notice") is None:
        return a.theirs("now", "it doesn't say what notice you have to give")
    return _in_weeks(a, "now", now["notice"], "None", "")


def _home(a) -> Match | None:
    home, options = a.facts.get("home"), a.item["options"]
    if _is(_ONE_OF_THESE, a.q) or any(_is(p, a.q) for p in (_IN, _HAVE, _OR_MOVE)):
        return _in_there(a, home) if home else a.theirs("home", "empty")
    m, what = next(((m, w) for p, w in _ME if (m := _is(p, a.q))), (None, ""))
    if not m:
        return None
    if not home:
        return a.theirs("home", "empty")
    if what == "state":
        asked = m["s"] or m["s2"]
        if home["code"] not in (("CA",) if asked == "province" else ("US",) if asked == "_US_ state" else ("US", "CA")):
            return a.theirs("home", "you don't live in one")
    if a.q.startswith("if located in _US_") and home["code"] != "US" or what == "zone" and home["code"] not in ("US", "CA"):
        return a.theirs("home", "it is about another country")
    if options:
        named = {"state": home["states"], "country": home["countries"]}.get(what)
        keys = lambda o: {places.key(p) for p in re.split(r"[()]| - ", o)} - {""}
        if named:
            return a.say("home", _one(options, lambda o: keys(o) & named and keys(o) <= home["states"] | home["countries"]))
        zones = {_zone(o) for o in options} - {""} if what == "zone" and home["zone"] else ()
        return a.say("home", _one(options, lambda o: _zone(o) == home["zone"]) if len(zones) > 1 else "")
    if what == "address":
        whole = home["street"] and home["city"] and f"{home['street']}, {home['city']}, {home['state']} {home['zip']}".strip(" ,")
        return a.say("home", whole) if whole else a.theirs("home", "it has no street in it")
    if what == "zone":
        return a.say("home", f"{home['zone']} Time") if home["zone"] else a.theirs("home", "it has no time zone in it")
    if what == "city state" and ("city state country" in a.beside or not home["state"]):
        what = "city state country"
    told = [home[w] for w in what.split() if home[w]]
    return a.say("home", ", ".join(told), "city state" if "city state" in what else "") if told else a.theirs("home", "it leaves that out")


def _zone(option: str) -> str:
    """The US time zone a choice names, and names nothing beside, or ""."""
    words = set(_norm(option).split())
    hours = {int(w) for w in words if w.isdecimal()} - {0}
    words = {w for w in words if not w.isdecimal()} - _ZONE_WORDS
    return next((zone for zone, (names, right) in ZONES.items() if words and words <= set(names.split()) and hours <= set(right)), "")


def _in_there(a, home) -> Match:
    """Whether they live in the place, or one of the places, that it names."""
    these, moving = _is(_ONE_OF_THESE, a.q), _is(_OR_MOVE, a.q)
    m = these or moving or _is(_HAVE, a.q) or _is(_IN, a.q)
    if these:
        listed = [n for s in a.beside if (n := _is(_OPEN_TO, s))]
        m, a.beside = listed[0] if len(listed) == 1 else None, [s for s in a.beside if not _OPEN_TO.fullmatch(s)]
    x = m["x"] if m else ""
    if re.fullmatch(_JOBS, x):
        there, mine = country_of(a.about), home["code"]
        if (not there or moving and there != mine or there in _WITHIN.get(mine, ()) or mine in _WITHIN.get(there, ())
                or any(re.search(r"_[A-Z]{2}_", s) for s in a.beside)):            # "...from Spain. Do you live in this country?"
            return a.theirs("home", "where you live doesn't settle this one")
        return a.yes_or_no("home", there == mine, there=there)
    names = _places_in(x)
    if not names or " and " in x or len(names) > 1 and " or " not in x and not _is(_HAVE, a.q):     # "Ontario, California"
        return a.theirs("home", "it asks for more than where you live, or names a place we don't know")
    got = [lives_in(home, n) for n in names]
    yes = True if True in got else False if None not in got else None
    if yes is None or moving and not yes:
        return a.theirs("home", "where you live doesn't settle this one")
    if yes and these and these["work"] and a.facts.get("move") != "no":
        return a.theirs("home", "it asks where you will work from too")
    if a.q.startswith("are you a resident") and a.facts.get("work") != ANY:
        return a.theirs("home", "it may mean residence by law")
    return a.yes_or_no("home", yes, there=names[0][1:3] if names[0][0] == "_" and len(names) == 1 else None)


def _move(a) -> Match | None:
    whence = _is(_FROM, a.q)
    if not whence and not _is(_MOVE, a.q):
        return None
    move, home, place = a.facts.get("move"), a.facts.get("home"), _plain(a.about.get("place"))
    if not move or not home:
        return a.theirs("move", "empty")
    if whence:
        if move != "no" or a.item["options"]:
            return a.theirs("move", "you would move for a job" if move != "no" else "it gives choices")
        return a.say("move", ", ".join(filter(None, (home["city"], home["state"]))), "from")
    near = {n for n in home["states"] | {places.key(home["city"])} if len(n) > 2 and f" {n} " in f" {places.key(place)} "}
    near |= home["states"] & {w.lower() for w in re.findall(r"\b[A-Z]{2}\b", place)}
    there = country_of(a.about)
    if there == home["code"]:                    # "Bangalore", from Bengaluru: a town we don't know may be theirs
        regions, ours = places._country(there).regions, _towns().get(places.key(home["city"]), ())
        near = near or any((there not in ours or any(p not in _towns() and not places.country_code(p) for p in parts))
                           and not any(p.lower() in regions for p in parts)
                           for parts in _spots(place) if places.country_code(parts[0]) != there)
    lives = ", ".join(filter(None, (home["city"], home["state"])))
    near = near or places.centre(lives, home["code"], 60).judge(place) == places.NEAR       # over a state line, say
    if near or there is None or move == "yes" and there != (home["code"] or None):
        return a.theirs("move", "you may live there already" if near else "that depends on where the job is")
    return a.yes_or_no("move", move == "yes")


def _how(text: str) -> set | None:
    """What a sentence says of how to write one's pay, or None when it says anything else."""
    out = set()
    while text:
        if not (m := _HOW.match(text)):
            return None
        out.add(m.lastgroup)
        text = text[m.end():]
    return out


def _pay(a) -> Match | None:
    m = _is(_PAY, a.q)
    if not m or (how := _how((m["how"] or "").strip())) is None:
        return None
    pay, options = a.facts.get("pay") or {}, a.item["options"]
    for s in a.beside[:]:
        if (more := _how(s)) is not None:
            how |= more
            a.beside.remove(s)
    if pay.get("open") and (options or not how & {"usd", "local", "number"}):        # true in any country's money
        if said := _one(options, lambda o: _norm(o) == "negotiable") if options else NEGOTIABLE:
            return a.say("pay", said)
    if options:
        return a.theirs("pay", "it gives choices")
    if country_of(a.about) not in ("", pay.get("country")) or "usd" in how and pay.get("country") != "US":
        return a.theirs("pay", "it may be paid in another country's money")
    text = pay.get("text") or ""
    a_years = "year" in how or re.search(r"\b(?:annual|yearly)\b", a.q)
    if "number" in how or a_years and re.search(r"(?i)\b(?:hour|hr|hourly|day|daily|week|month)", text) \
            and not re.search(r"(?i)\b(?:year|yr|annual|annum)", text):
        return a.say("pay", pay["year"]) if pay.get("year") else a.theirs(
            "pay", "it takes one amount, and you haven't given one for a year in My answers")
    return a.say("pay", text)


def _start(a) -> Match | None:
    return _in_weeks(a, "start", a.facts.get("start"), "Right away", " after an offer") if _is(_START, a.q) else None


def _in_weeks(a, fact, weeks, none, after) -> Match:
    if weeks is None:
        return a.theirs(fact, "empty")
    if options := a.item["options"]:
        spans = [_weeks(o) for o in options]
        got = [o for o, r in zip(options, spans) if r and r[0] <= weeks <= r[1]]
        return a.say(fact, got[0] if len(got) == 1 and None not in spans else "")
    return a.say(fact, f"{weeks} week{'s' if weeks != 1 else ''}{after}" if weeks else none)


def _weeks(option: str):
    t = _plain(option).casefold().replace("\u2013", "-").strip(" .")
    if t in ("immediate", "immediately", "right away", "none", "now"):
        return 0, 0
    m = re.fullmatch(r"(\d{1,2})(?: ?(?:-|to) ?(\d{1,2})|\+)? weeks?", t)
    return m and (int(m[1]), float("inf") if "+" in t else int(m[2] or m[1]))


def _adult(a) -> Match | None:
    return a.yes_or_no("adult", True) if _is(_ADULT, a.q) else None


# ── the employer's privacy notice ────────────────────────────────────────────

_DOC = (r"(?:(?:_co_|'s|our|the|this) ){0,3}(?:(?:global|job|applicant|candidate|recruitment|and|data) ){0,5}privacy (?:notice"
        r"|policy|statement)")
_DOCS = rf"{_DOC}(?: and {_DOC})?"
_BY = (r"(?:by(?: (?:selecting|clicking|checking|submitting|applying|on|for|the|this|my|your|i|agree|acknowledge|accept|submit"
       r"|application|job|button|box|below|and)){1,9} )?")
_I = r"(?:i|you|the candidate)"
_ACK = rf"(?:{_I}|please) (?:acknowledges?|confirm|understand|agree)(?: and agrees?)?(?: that)?"
_ACCEPTS = re.compile("|".join((                 # having read the notice, or a yes to the application being processed
    rf"{_BY}(?:{_ACK} )?{_I} have read(?: and (?:understood|understand|agree to|consent to))? (?:the terms of )?{_DOCS}"
    r"(?: and understand how your data will be processed to evaluate your candidacy"
    r"| and consent to the use of your personal information as described)?",
    rf"{_BY}(?:{_I}|please review and) (?:acknowledge|accept|agree to|consent to)(?: receipt of)? {_DOCS}(?: linked below)?",
    rf"{_BY}{_ACK} (?:_co_ processes data|(?:my application|the information i have provided as part of this job application"
    rf"|any personal data contained in their application or supporting materials)"
    rf" will be processed) in accordance with {_DOCS}",
    rf"{_BY}{_I} consent to the processing of (?:my|your) personal data in accordance with {_DOCS}",
    rf"do you consent to _co_ processing your personal (?:data"
    rf"|information) for the purposes? of (?:assessing your candidacy for this position"
    rf"|this application)(?: in accordance with {_DOCS})?",
    rf"{_BY}i agree to allow _co_ to store and process my data for the purpose of considering my eligibility regarding my current "
    rf"application for employment")))
_NOTICES = re.compile("|".join((                 # and what stands beside it, which asks for nothing
    rf"{_DOC}(?: (?:and )?{_DOC})?(?: _(?:US|CA)_)?(?: politique de confidentialite des candidats de _co_ quebec)?(?: additional "
    rf"information for california residents here)?",
    rf"(?:read|please click here to read|to read|for additional details please see) {_DOC}(?: please click this link here"
    rf"| linked below)?",
    r"please review the linked document|veuillez consulter le document lie"
    r"|before submitting your application please review the points below|processing of personal data",
    r"this privacy notice is not a contract express or implied and it does not set terms or conditions of employment",
    rf"when you apply to a job with a _co_ group company information you submit will be processed by _co_ in accordance with {_DOC}",
    r"when you apply to a job on this site the personal data contained in your application will be collected by _co_(?: inc)?(?: and "
    r"or one of its subsidiaries)?(?: _co_)?"
    r" using greenhouse software inc a cloud services provider located in _US_ greenhouse",
    r"greenhouse is engaged by _co_ to help manage its recruitment and hiring processes",
    rf"for more information about how your personal data will be processed by _co_ and any rights you may have please review {_DOC}(?: "
    rf"at(?: (?:support|candidate|privacy|notice)){{0,4}})?",
    r"if you have any questions about our privacy practices please contact")))
_AGREES = re.compile(r"(?:yes )?(?:i )?(?:acknowledged?|agree|accept|consent"
                     r"|confirm)(?: (?:and|or|i|acknowledge|agree|accept|consent|confirm)){0,4}(?: the above statement)?")
_BINDS = re.compile(r"terms|arbitrat|sms|consent|agree|condition", re.I)          # in a link: more than a notice
_REFUSES = re.compile(r"no|(?:no )?i (?:do not|don't) (?:acknowledge|agree|accept|consent|confirm)|disagree|i disagree")


def _only_privacy(text: str, company: str) -> str:
    """"yes" when a text says they accept the employer's privacy notice and nothing else,
    "no" when it only points to the notice, "" when it says anything more."""
    words = _plain(text).split()
    links = [w for w in words if re.search(r"://|\w\.\w{1,9}/", w)]
    text = " ".join(w for w in words if w not in links and "@" not in w)
    said = [n for s in _SPLIT.split(text) if (n := _norm(s, company))] if len(text) <= 2 * _LABEL else []
    if len(links) > len(re.findall(r"privacy (?:notice|policy|statement)", " ".join(said))) or any(map(_BINDS.search, links)):
        return ""                                # one link for each notice it names
    if not said or not all(_is(_ACCEPTS, s) or _is(_NOTICES, s) for s in said):
        return ""
    return "yes" if any(_is(_ACCEPTS, s) for s in said) else "no"


def privacy_notice(text, company) -> bool:
    """Is this whole line nothing but having read or accepting the employer's privacy
    notice, or a yes to the application being processed?"""
    return _only_privacy(text, company) == "yes"


def _privacy(item, facts, company) -> Match | None:
    options = item["options"]
    read = [_only_privacy(t, company) for t in (item["label"], item["hint"]) if re.search(r"\w", t)]
    if not options or not read or "" in read:
        return None
    asks = "yes" in read
    says = [_norm(o, company) for o in options]
    takes = [bool(_is(_AGREES, s, _CHOICE) or privacy_notice(o, company) or asks and s == "yes") for o, s in zip(options, says)]
    if sum(takes) != 1 or not all(t or _is(_REFUSES, s, _CHOICE) for t, s in zip(takes, says)):
        return Match("privacy", why="none of its choices says just that")
    return Match("privacy", options[takes.index(True)])


# ── self-identification (apply_form hands the values in; it alone opens their file) ──

SELF_ID_FIELDS = {               # for the page: each question, and what may be answered to it
    "pronouns": ("What are your pronouns?", (("he", "He/him"), ("she", "She/her"), ("they", "They/them"),
                                             (DECLINE, "Prefer not to answer"))),
    "gender": ("What is your gender?", (("man", "Man"), ("woman", "Woman"), ("nonbinary", "Non-binary"),
                                        (DECLINE, "Prefer not to answer"))),
    "hispanic": ("Are you Hispanic or Latino?", (("yes", "Yes"), ("no", "No"), (DECLINE, "Prefer not to answer"))),
    "race": ("What is your race?", (
        ("white", "White"), ("black", "Black or African American"), ("east asian", "East Asian"), ("south asian", "South Asian"),
        ("southeast asian", "Southeast Asian"), ("asian", "Asian"), ("native", "American Indian or Alaska Native"),
        ("pacific", "Native Hawaiian or other Pacific Islander"), ("mena", "Middle Eastern or North African"),
        ("several", "Two or more races"), (DECLINE, "Prefer not to answer"))),
    "veteran": ("Have you served in the military?", (
        ("never", "No, I have never served in any country's military"),
        ("served", "Yes, in the US military, and I am not a protected veteran"),
        ("protected", "Yes, in the US military, and I am a protected veteran"), (DECLINE, "Prefer not to answer"))),
    "disability": ("Do you have a disability, or have you had one?", (       # as the federal form words them
        ("yes", "Yes, I have a disability, or have had one in the past"),
        ("no", "No, I do not have a disability and have not had one in the past"), (DECLINE, "Prefer not to answer"))),
    "rest": ("Any other question like these", ((DECLINE, "Prefer not to answer"),)),
}
_IDENTIFY = r"(?:do )?(?:you )?(?:most )?(?:closely )?identify (?:as|with)"
_YOUR = r"(?:(?:please )?(?:identify|indicate|select) your |what is your |your |voluntary self identification of )?"
_GENDER = r"gender(?: (?:or gender )?identity)?"
_RACE = r"(?:race(?:(?: or| and)? (?:ethnicity|ethnic group))?|race and or ethnicity|ethnicity(?: race)?|ethnic background)"
_ASIDES = r"(?: optional| select one| please select one| mark all that apply| select all that apply| choose all that apply| options)?"
_ABOUT_YOU = {field: re.compile(rf"(?:{p}){_ASIDES}") for field, p in {       # the whole question
    "pronouns": r"(?:what are )?(?:your )?(?:preferred |personal )?pronouns|please share your gender pronouns",
    "gender": rf"{_YOUR}{_GENDER}|(?:which|what) {_GENDER} {_IDENTIFY}|how do you identify gender identity|i identify my gender as"
              rf"|how would you describe your {_GENDER}",
    "hispanic": r"(?:are you )?hispanic(?: or)? latin[oax]|hispanic ethnicity",
    "race": rf"{_YOUR}{_RACE}|how do you identify race ethnicity|(?:which|what) {_RACE} {_IDENTIFY}|i identify my {_RACE} as"
            rf"|please select up to 2 ethnicities that {_IDENTIFY}"
            r"|how would you describe your racial ethnic background",
    "veteran": r"(?:what is your |please identify your )?(?:protected |military )?veteran status"
               r"|if you are based in _US_ what is your veteran status|what is your military status"
               r"|are you a veteran(?: have you served in the military)?|are you a protected veteran"
               r"|(?:are you|please indicate if you are) a veteran or active member of _US_ armed forces",
    "disability": r"(?:what is your )?disability status|do you (?:live with|have) a disability(?: as outlined by the ada)?"
                  r"|are you a person with a disability|i have a disability",
}.items()}
_HARMLESS_HINT = re.compile(r"if you'd like to please let us know your pronouns|please identify your (?:gender|race|veteran status)"
                            r"|this information is being requested to help us maintain equal opportunities best practices and comply "
                            r"with legal requirements"
                            r"|the submission of this information is entirely voluntary"
                            r"|the information you provide will not be (?:visible to or used by our decision makers"
                            r"|used in our decision making)"
                            r" and will not subject you to any adverse treatment"
                            r"|_co_ is committed to maintaining the same safe and inclusive environment for candidates as for "
                            r"our team members"
                            r"|addressing you by the correct pronoun is an important part of this commitment")
_WHO = (r"(?:(?:an? )?(?:(?:member|part) of )?(?:the |an? )?(?:transgender|person of (?:colou?r|transgender experience)"
        r"|(?:2s)?lgb\w*(?: (?:community|person))?|first generation (?:professional|college student|college graduate|graduate|student)"
        r"|neurodiver(?:se|gent)|(?:visible|ethnic) minority|indigenous(?: person)?|aboriginal(?: person)?))")
_WHAT = (r"(?:sexual orientation|transgender status|age(?: (?:group|range|bracket))?|religion(?: or belief)?|religious belief"
         r"|marital status|socio ?economic background|caste|neurodiversity)")
_REST = re.compile(rf"(?:(?:are you|do you (?:identify|consider yourself)(?: as| to be)?|i (?:am|identify as|consider myself)) {_WHO}"
                   rf"|{_YOUR}{_WHAT}|(?:which|what) {_WHAT} {_IDENTIFY}|i identify my {_WHAT} as|how would you describe your {_WHAT})"
                   rf"{_ASIDES}")                # the whole question again: a job may ask about any of these
# The brackets in a choice that change nothing for whoever takes it.
_GLOSS = re.compile(r"\((?:not (?:of )?hispanic[^()]*|(?:inclusive of|a person having origins in) [^()]*)\)", re.I)
_PROTECTED = (r"(?:i identify as one or more of the classifications of (?:a )?protected veterans?(?: listed above)?"
              r"|(?:yes )?i am a protected veteran|i identify as a protected veteran"
              r"|i am a veteran and i belong to a classification of protected veterans)")
_NOT_PROTECTED = r"(?:no )?i am not a protected veteran"
_YES_VETERAN = r"yes(?: i am a veteran(?: or active member)?)?"
_BLACK = r"(?!black african$)black(?: or(?: of)?| of)?(?: african(?: or african american)?(?: american| descent| heritage)?)?"
_ANY_ASIAN = r"asian(?: or asian american)?"
_SPELT = {                       # how forms spell each answer, the closest first
    "pronouns": {"he": (r"he him(?: his)?",), "she": (r"she her(?: hers?)?",), "they": (r"they them(?: theirs?)?",)},
    "gender": {"man": (r"male|man",), "woman": (r"female|woman",), "nonbinary": (r"non ?binary(?: (?:or )?third gender)?",)},
    "hispanic": {"yes": (r"yes|hispanic or latin[oax]",), "no": (r"no|not hispanic or latin[oax]",)},
    "race": {"white": (r"white(?: (?:or )?(?:european|caucasian))?|caucasian",), "black": (_BLACK,), "asian": (_ANY_ASIAN,),
             "east asian": (r"east asian", _ANY_ASIAN), "south asian": (r"south asian", _ANY_ASIAN),
             "southeast asian": (r"southeast asian", _ANY_ASIAN),
             "native": (r"(?:indigenous )?(?:american indian|native american) or alaskan? native",),
             "pacific": (r"(?:native )?hawaiian or (?:other )?pacific islander|pacific islander or native hawaiian",),
             "mena": (r"middle eastern (?:or )?north african(?: native)?",),
             "several": (r"two or more races|multiple ethnic groups|multiracial(?: multiethnic)?",)},
    "veteran": {"never": (r"(?:no )?i am not a veteran(?: or active member| i did not serve in the military)?|no military service"
                          r"|i have never served in the military|no", _NOT_PROTECTED),
                "served": (r"i identify as a (?:veteran but not a protected|non protected) veteran"
                           r"|i am a veteran and i do not belong to a classification of protected veterans"
                           r"|yes i am a veteran(?: or active member)?",),
                "protected": (_PROTECTED, r"yes i am a veteran(?: or active member)?")},
    "disability": {"yes": (r"yes i have a disability or have had one in the past"
                           r"|yes i have a disability or (?:have a history record of having|previously had) a disability",),
                   "no": (r"no(?: i (?:do not|don't) have a disability(?: and have not had one in the past"
                          r"| or(?: have)? a history record of having a disability)?)?",)},
}


def self_id(item, mine) -> tuple[str, str]:
    """(the field a question asks, the form's own choice for what the person said of
    themselves), each "" when there is none. `mine` is what they saved by field, and
    "rest" there is DECLINE when they want to decline every other question of this kind."""
    options, label = _read(item["options"]), _plain(item["label"])
    label = _norm(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", label)) if len(label) <= _LABEL else ""
    field = next((f for f, p in _ABOUT_YOU.items() if _is(p, label)), "")
    read = {o: _norm(_GLOSS.sub(" ", o) if field == "race" or "nclusive of" in o else o) for o in options}
    decline = _one(options, lambda o: _is(_DECLINES, _norm(o), _CHOICE))
    if field == "race" and all("hispanic" in r for o, r in read.items() if r and o != decline) and any(read.values()):
        field = "hispanic"                       # "Ethnicity": Hispanic or not
    if len(options) < 2:                         # "I decline to answer the questions below": theirs to tick
        return field, ""
    if not field:
        return ("rest", decline) if mine.get("rest") == DECLINE and decline and _is(_REST, label) else ("", "")
    value = mine.get(field)
    if value == DECLINE:
        return field, decline
    beside = [_norm(s) for s in _SPLIT.split(_plain(item["hint"])[:_LABEL]) if re.search(r"\w", s)]
    if not value or any(not _is(_HARMLESS_HINT, s) for s in beside):
        return field, ""
    if field == "race" and mine.get("hispanic") != "no" and any(re.search(r"hispanic|latin|spanish|chican", _norm(o)) for o in options):
        return field, ""                         # one box for two answers
    if value in ("white", "black", "asian") and sum(value in r.split() for r in read.values()) > 1:
        return field, ""                         # "Black Caribbean" and "Black African": it asks which
    found = next(filter(None, (_one(options, lambda o: _is(p, read[o], _CHOICE)) for p in _SPELT[field].get(value, ()))), "")
    others = [read[o] for o in options if o not in (found, decline)]
    if (field, value) == ("veteran", "served") and (not found or "protected" in label and read[found].startswith("yes")):
        found = _one(options, lambda o: _is(_NOT_PROTECTED, read[o]))            # true of them, unless a choice says they served
        others = [r for o, r in read.items() if o not in (found, decline)]
        return field, found if all(_is(_PROTECTED, r, _CHOICE) or "protected" in label and _is(_YES_VETERAN, r) for r in others) else ""
    if field == "veteran" and read.get(found) == "no" and not all(_is(rf"{_PROTECTED}|{_YES_VETERAN}", r, _CHOICE) for r in others):
        return field, ""                         # beside "I am a veteran's spouse", a no says more
    return field, found
