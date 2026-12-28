"""Employers the person never wants to apply to: `filter.never_apply` in the
search config, a list of names.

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
from pathlib import Path

from pipeline import search_config
from pipeline._batch_common import has_non_latin_letter, name_form

KEY = "never_apply"
REFUSAL = ("{company} is on your never-apply list, so nothing is prepared for it. "
           "To change that, take it off never_apply in your search settings.")

_warned: set[str] = set()


def _words(name: str) -> str:
    text = name_form(html.unescape(str(name or ""))).casefold().replace("&", " and ")
    return " ".join(re.findall(r"[^\W_]+", re.sub(r"['’`.]", "", text)))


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
        if repr(value) not in _warned:
            _warned.add(repr(value))
            print(f"[never-apply] WARNING: filter.{KEY} is not a list of names, so it is "
                  "NOT in effect. Write one name per line, each after a dash.")
        return []
    return [str(v) for v in value if v is not None and _words(v)]


def listed(cfg=None, root: Path = search_config.ROOT) -> tuple[str, ...]:
    """Every name in effect: `cfg`'s, the shared config's and the local one's."""
    found = names_in(cfg) if cfg is not None else names_in(search_config.load_search_config(root=root))
    for path in (search_config.SHARED_SEARCH_CONFIG, search_config.LOCAL_SEARCH_CONFIG):
        if (root / path).exists():
            found += names_in(search_config.load_search_config(path, root))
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
    return False
