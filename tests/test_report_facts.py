"""pipeline/report_facts.py: what an evaluation says about pay, fit and concern,
in the shapes models have written it."""

import pytest

from pipeline.report_facts import FITS, PAY_CHARS, facts, pay

SUMMARY = """# Evaluacion: Acme - Analyst

## Machine Summary

```yaml
company: "Acme"
final_decision: "Apply"
hard_stops: []
soft_gaps:
  - "No **SQL** on record."
  - "Smaller team."
top_strengths:
  - "Five years of reporting work."
  - "Ran `month-end` close."
  - "Wrote the handbook."
  - "A fourth."
```
"""


def _report(a="", d="") -> str:
    return f"{SUMMARY}\n## A) Resumen del Rol\n{a}\n\n## D) Comp y Demanda\n{d}\n\n## E) Plan\n- Pay: $1\n"


def test_fit_and_concern_in_the_reports_own_order():
    assert facts(_report()) == {
        "decision": "Apply", "pay": "", "blocker": False, "concern": "No SQL on record.",
        "fits": ["Five years of reporting work.", "Ran month-end close.", "Wrote the handbook."]}
    assert len(facts(_report())["fits"]) == FITS


def test_a_hard_stop_is_the_concern():
    seen = facts(SUMMARY.replace("hard_stops: []", 'hard_stops: ["Needs a nursing licence."]'))
    assert seen["concern"] == "Needs a nursing licence." and seen["blocker"] is True


@pytest.mark.parametrize("report", ["", "# Report\nStrong fit.", "## Machine Summary\n```yaml\n: [\n```\n"])
def test_a_report_that_says_nothing_is_blank(report):
    assert facts(report) == {"decision": "", "pay": "", "fits": [], "concern": "", "blocker": False}


@pytest.mark.parametrize("a, d, expected", [
    # The summary table's row, when there is one.
    ("| Remote | Yes |\n| Pay | $90,000 to $110,000, stated in the posting |", "- **Stated pay:** $1",
     "$90,000 to $110,000, stated in the posting"),
    ("| **Compensation** | Not stated |", "", "Not stated"),
    # The pay section: the line about the posting's pay, wherever it is.
    ("", "- **Comp score: 3/5.** An estimate.\n- **Posted pay:** None in the posting.",
     "Posted pay: None in the posting."),
    ("", "Stated range: **$50K-$60K**.", "Stated range: $50K-$60K."),
    # A label on its own line, with the figures listed under it.
    ("", "**Posted pay (stated):**\n- California: $130,000 - $180,000\n- Elsewhere: $115,000 - $165,000\n\n"
         "The candidate is in Texas.",
     "Posted pay (stated): California: $130,000 - $180,000; Elsewhere: $115,000 - $165,000"),
    # No such line: the first with a figure in it.
    ("", "- Demand is steady.\n- Roles like this pay about 95,000 a year.",
     "Roles like this pay about 95,000 a year."),
    # A score is not pay.
    ("", "- **Comp score: 4/5 (estimate).**", ""),
    # Another section's line is not this one's.
    ("", "", ""),
])
def test_pay_as_the_evaluation_put_it(a, d, expected):
    assert pay(_report(a, d)) == expected


def test_a_long_line_is_cut_at_a_sentence_or_a_word():
    whole = "Posted pay: $90,000 to $110,000 base, plus a yearly bonus paid each March, in the posting's own words here, and nothing more. "
    text = pay(_report(d="- " + whole + "Benefits are listed " + "and more " * 40))
    assert text == whole.strip()
    text = pay(_report(d="- Posted pay: " + "word " * 100))
    assert len(text) <= PAY_CHARS + 1 and text.endswith("word…")
