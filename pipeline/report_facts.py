"""What a person deciding whether to apply wants from a role's evaluation: the
pay, why it fits, and the biggest concern.

Read out of the report as it was written and never judged again here, so a kit
or a daily message costs nothing to make and cannot disagree with the report it
sits beside. Every field may be blank: a report says what its model wrote, and
an older one may lack a section. Plain text, for a page that sets it as text."""
from __future__ import annotations

import re

from pipeline._batch_common import one_line, parse_machine_summary

FITS = 3                 # strengths shown; the report lists up to five
PAY_CHARS = 240

_MARKS = re.compile(r"\*\*|__|`")
_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
# The summary table's pay row, in the labels models have used for it.
_PAY_ROW = re.compile(r"^\|[ \t]*(?:\*\*)?(?:stated |posted )?(?:pay|salary|comp(?:ensation)?)\b[^|\n]*\|"
                      r"([^|\n]+)\|", re.M | re.I)
_PAY_LINE = re.compile(r"(?:the )?(?:stated|posted|posting|pay|salary|base|comp)\b", re.I)
_PAY_SCORE = re.compile(r"comp\w*\s+(?:score|fit)", re.I)
_MONEY = re.compile(r"[$€£]\s?\d|\b\d{2,3}(?:,\d{3}|k)\b", re.I)


def _plain(text) -> str:
    return one_line(_MARKS.sub("", str(text or "")))


def _section(report: str, letter: str) -> str:
    """The text of the report's `## A) …` block, "" for none."""
    m = re.search(rf"^##[ \t]+{letter}\).*$", report, re.M)
    if not m:
        return ""
    rest = report[m.end():]
    end = re.search(r"^##[ \t]", rest, re.M)
    return rest[:end.start()] if end else rest


def _shorten(text: str, limit: int) -> str:
    """`text` in at most `limit` characters: whole sentences when they fit in
    the second half of it, else cut at a word."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    stop = max(head.rfind(". "), head.rfind("; "))
    if stop >= limit // 2:
        return head[:stop + 1]
    return head[:head.rfind(" ")].rstrip(",;:") + "…"


def pay(report: str) -> str:
    """What the evaluation says about pay, in its own words: the summary
    table's row, else the first line of the pay section about the posting's
    pay, else the first there with a figure in it. "" when it says nothing."""
    if row := _PAY_ROW.search(_section(report, "A")):
        if text := _plain(row[1]):
            return _shorten(text, PAY_CHARS)
    items: list[str] = []
    for line in _section(report, "D").splitlines():
        text = line.strip()
        if not text or set(text) <= {"-", "|", ":", " "}:
            continue
        bullet = _BULLET.match(text)
        # "Posted pay:" on a line of its own, with the figures listed under it.
        if bullet and items and (line[:1].isspace() or items[-1].endswith(":")
                                 or items[-1].endswith(";")):
            items[-1] += f" {text[bullet.end():]};"
        else:
            items.append(_plain(_BULLET.sub("", text)))
    items = [_plain(i).rstrip(";") for i in items]
    said = next((i for i in items if _PAY_LINE.match(i) and not _PAY_SCORE.match(i)), "")
    return _shorten(said or next((i for i in items if _MONEY.search(i)), ""), PAY_CHARS)


def _items(value) -> list[str]:
    if isinstance(value, str):
        value = [value]
    return [t for t in map(_plain, value if isinstance(value, list) else []) if t]


def facts(report: str) -> dict:
    """{"decision", "pay", "fits": [...], "concern", "blocker"} from one report's
    text. `concern` is the first hard stop, with `blocker` True, else the first
    soft gap: the evaluation lists the ones that matter most first."""
    summary = parse_machine_summary(report)
    decision = summary.get("final_decision")
    if isinstance(decision, list):
        decision = decision[0] if decision else ""
    stops = _items(summary.get("hard_stops"))
    concerns = stops or _items(summary.get("soft_gaps"))
    return {"decision": _plain(decision), "pay": pay(report),
            "fits": _items(summary.get("top_strengths"))[:FITS],
            "concern": concerns[0] if concerns else "", "blocker": bool(stops)}
