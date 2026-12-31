"""Employers the person never wants to apply to: `filter.never_apply` in the
search config, a list of names, and those added on the board's Auto panel.

A row from one is dropped before it is scored (filter), and a role already on
the tracker stays there, tagged, and out of everything that picks, prepares or
hands over a role: `data.parse_applications` puts `never_apply` on the row, as it
does `area`, so no reader has a rule of its own.

Both config files count. A local override (search.local.yml) that lacks the list
must not switch it off, which is also why a list that cannot be read is said out
loud and not taken for an empty one.

A name matches as whole words anywhere in the company's name, so "Example Bank"
covers "Example Bank, N.A." and not "Example Banking Tools". Only the company is
read here: a description that names one may be listing its customers."""
from __future__ import annotations

import html
import re
from functools import lru_cache
from pathlib import Path

from pipeline import search_config
from pipeline._batch_common import LEGAL_SUFFIXES, _collapse_initialisms, _employer_tokens, has_non_latin_letter, name_form

KEY = "never_apply"
REFUSAL = ("{company} is on your never-apply list, so nothing is prepared for it. "
           "To change that, take it off never_apply in your search settings, or off the list in Auto.")

_warned: set[str] = set()


def _words(name: str) -> str:
    text = name_form(html.unescape(str(name or ""))).casefold().replace("&", " and ")
    return " ".join(re.findall(r"[^\W_]+", re.sub(r"['’`.]", "", text)))


@lru_cache(maxsize=4096)     # asked of every row of the board, each time it is read
def _stem(name: str) -> tuple[str, ...]:
    """The words of a company's name without its "Inc." or "Corporation"."""
    words = _collapse_initialisms(_employer_tokens(html.unescape(name)))
    while len(words) > 1 and words[-1] in (*LEGAL_SUFFIXES, "and"):       # "Example and Company" as "Example & Co."
        words = words[:-1]
    return tuple(words)


def names_in(cfg) -> list[str]:
    """The names one config lists. A single name written without the list dash
    counts; anything else that is not a list is warned about."""
    section = cfg.get("filter") if isinstance(cfg, dict) else None
    value = section.get(KEY) if isinstance(section, dict) else None
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        _warn(repr(value), f"filter.{KEY} is not a list of names, so it is NOT in effect. Write one name per line, each after a dash.")
        return []
    return [str(v) for v in value if v is not None and _words(v)]


def _warn(about: str, what: str) -> None:
    """Once for each thing that is wrong."""
    if about not in _warned:
        _warned.add(about)
        print(f"[never-apply] WARNING: {what}")


def listed(cfg=None, root: Path = search_config.ROOT) -> tuple[str, ...]:
    """Every name in effect: `cfg`'s, the shared config's, the local one's and Auto's."""
    found = names_in(cfg) if cfg is not None else names_in(search_config.load_search_config(root=root))
    for path in (search_config.SHARED_SEARCH_CONFIG, search_config.LOCAL_SEARCH_CONFIG):
        if (root / path).exists():
            found += names_in(search_config.load_search_config(path, root))
    from pipeline import applications            # it imports the form filler's modules, which a scrape has no use for
    try:
        found += applications.auto()["never"]
    except applications.Refused:                 # nothing is sent by the form filler then, and the board says so
        _warn("auto", "Auto's settings can't be read, so the names listed there are NOT in effect.")
    return tuple(dict.fromkeys(found))


def matches(company: str | None, names) -> bool:
    """Is this company one of `names`?"""
    words = _words(company)
    if not words:
        return False
    for name in names:
        wanted = _words(name)
        # No spaces between words in many scripts, so a part of the name is a match there.
        if wanted in words if has_non_latin_letter(name) else f" {wanted} " in f" {words} ":
            return True
        if (stem := _stem(str(name))) and stem == _stem(str(company or "")):     # "Example, Inc." covers "Example" and "Example Corp."
            return True
    return False
