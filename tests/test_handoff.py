"""Tests for pipeline/handoff.py — the browser-agent handoff stage.

This is the signed-off spec. It covers four concerns:
  1. Dedup-key normalization (company suffixes, req-ids, parens, levels, case).
  2. Parsing JOB_LOG.md into a structured status tracker (exact for the tables,
     precision-first best-effort for prose skips).
  3. Reconcile precedence + the agent writeback loop.
  4. Building the work-order (queue minus tracker, ranked, board-filtered)
     and the CLI wiring.
"""

import json
import os
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pipeline import employer_posting, handoff, kit_files
from pipeline.role_select import ApplyJob
from pipeline.resume_text import RENDERED_RESUME_PDF, RENDERED_SOURCE_MARK, render_mark
from pipeline.app import data as app_data
from tests.conftest import nameless


# A compact but representative JOB_LOG.md. Exercises every parseable shape:
#   - the ## Applied table (2 rows, different boards)
#   - a Work-at-a-Startup table (one SUBMITTED -> applied, one draft -> drafted)
#   - ## Needs Thomas + ## To finish manually bullets (-> handoff), incl. a
#     struck-through (resolved) bullet that must NOT be emitted
#   - a ### Skipped section with a bold "Company — Role" pair
#   - decoy prose: a company named in passing that must NOT become a skip
SAMPLE_JOB_LOG = """# Job Application Log

## Applied
| Date | Company | Role | Location / Comp | Board | Method |
|------|---------|------|------------------|-------|--------|
| 2026-07-02 | Ryan, LLC | Full Stack AI Engineer | Plano, hybrid | Indeed | Workday |
| 2026-07-02 | Temu | Software Engineer - Ads | Remote, $100K | LinkedIn | Easy Apply |

## Needs Thomas — next-step action required
- **micro1 — Software Engineer, micro Platforms**: submitted, needs a live AI interview.

## To finish manually (external ATS — resume prepped, not yet submitted)
- **JPMorganChase — Experienced Software Engineer, Java/Python**: needs a JPMC account.
- ~~GEICO — Solutions Engineer II - Networking~~ — **SUBMITTED 2026-07-02**, done.

## Work at a Startup
### Drafted — awaiting Thomas's review/send
| Date | Company | Role | Location | Job ID | Note |
|------|---------|------|----------|--------|------|
| 2026-07-03 | Corgi Insurance | Software Engineer | Dallas, TX | 94300 | **SUBMITTED**, confirmed by Thomas. |
| 2026-07-03 | Draftco | Product Engineer | Remote | 999 | Draft saved, awaiting review. |

### Skipped this run
- **Falconer — Software Engineer, Full-Stack** (LinkedIn, San Francisco): explicitly On-site.
- Considered Crogl in passing here, but this sentence is not a bold skip pair.
"""


def _sample_queue_rows():
    """Queue rows covering: 2 applied, 2 handoff, 1 skipped, plus 4 genuinely
    fresh (Curri, Crogl, Oddball, Solugenix)."""
    return [
        {"num": "1", "score": 4.7, "company": "Ryan", "role": "Full Stack AI Engineer",
         "status": "Evaluated", "url": "https://www.indeed.com/viewjob?jk=a1", "report": "", "verdict": ""},
        {"num": "2", "score": 4.2, "company": "Temu", "role": "Software Engineer - Ads",
         "status": "Evaluated", "url": "https://www.linkedin.com/jobs/view/2", "report": "", "verdict": ""},
        {"num": "3", "score": 4.5, "company": "JPMorganChase", "role": "Experienced Software Engineer, Java/Python",
         "status": "Evaluated", "url": "https://www.indeed.com/viewjob?jk=a3", "report": "", "verdict": ""},
        {"num": "4", "score": 4.0, "company": "micro1", "role": "Software Engineer, micro Platforms",
         "status": "Evaluated", "url": "https://www.indeed.com/viewjob?jk=a4", "report": "", "verdict": ""},
        {"num": "5", "score": 3.9, "company": "Falconer", "role": "Software Engineer, Full-Stack",
         "status": "Evaluated", "url": "https://www.linkedin.com/jobs/view/5", "report": "", "verdict": ""},
        {"num": "6", "score": 4.7, "company": "Curri", "role": "Software Engineer",
         "status": "Evaluated", "url": "https://www.linkedin.com/jobs/view/6", "report": "", "verdict": ""},
        {"num": "7", "score": 4.6, "company": "Crogl", "role": "AI Engineer",
         "status": "Evaluated", "url": "https://www.linkedin.com/jobs/view/7", "report": "", "verdict": ""},
        {"num": "8", "score": 4.4, "company": "Oddball", "role": "Backend Engineer",
         "status": "Evaluated", "url": "https://www.indeed.com/viewjob?jk=a8", "report": "", "verdict": ""},
        {"num": "9", "score": 3.8, "company": "Solugenix", "role": "Production Support Engineer",
         "status": "Evaluated", "url": "https://www.indeed.com/viewjob?jk=a9", "report": "", "verdict": ""},
    ]


@pytest.fixture
def queue_file(tmp_path):
    path = tmp_path / "evaluated-roles-by-score.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in _sample_queue_rows()) + "\n", encoding="utf-8")
    return path


def _tracked_by_key(tracked):
    return {t.key: t for t in tracked}


# ── 1. Normalization / keys ────────────────────────────────────────────────────
class TestRoleKey:
    def test_company_legal_suffix_stripped(self):
        assert handoff.role_key("Ryan, LLC", "Full Stack AI Engineer") == \
               handoff.role_key("Ryan", "Full Stack AI Engineer")

    def test_company_suffix_variants(self):
        base = handoff.role_key("Post Acute Analytics", "Full Stack Software Engineer")
        for variant in ("Post Acute Analytics Inc", "Post Acute Analytics, Inc.", "POST ACUTE ANALYTICS INC"):
            assert handoff.role_key(variant, "Full Stack Software Engineer") == base

    def test_reqid_in_brackets_stripped(self):
        assert handoff.role_key("Skill", "Software Engineer [210669]") == \
               handoff.role_key("Skill", "Software Engineer")

    def test_reqid_in_parens_stripped(self):
        # A parenthetical that is clearly a req/id is noise.
        assert handoff.role_key("Ryan", "Full Stack AI Engineer (req R0019979)") == \
               handoff.role_key("Ryan", "Full Stack AI Engineer")

    def test_alphabetic_paren_qualifier_preserved(self):
        # A real qualifier like team/scope must NOT collapse two distinct roles
        # at the same company (precision over-merge guard).
        assert handoff.role_key("Acme", "Software Engineer (Backend)") != \
               handoff.role_key("Acme", "Software Engineer (Frontend)")

    def test_level_marker_preserved(self):
        assert handoff.role_key("Acme", "Software Engineer") != \
               handoff.role_key("Acme", "Software Engineer II")

    def test_case_insensitive(self):
        assert handoff.role_key("ACME", "SOFTWARE ENGINEER") == \
               handoff.role_key("acme", "software engineer")

    def test_holdings_suffix_stripped(self):
        # Real miss: JOB_LOG "Sally Beauty Holdings" vs queue "Sally Beauty".
        assert handoff.role_key("Sally Beauty Holdings", "IT AI Engineer") == \
               handoff.role_key("Sally Beauty", "IT AI Engineer")

    def test_trailing_city_state_decoration_stripped(self):
        # Indeed reposts the identical req under per-city titles.
        assert handoff.role_key("Speechify", "Software Engineer, Platform - College Station, TX, USA") == \
               handoff.role_key("Speechify", "Software Engineer, Platform")

    def test_trailing_worktype_decoration_stripped(self):
        assert handoff.role_key("YO IT Consulting", "Node.js Software Engineer - Remote") == \
               handoff.role_key("YO IT Consulting", "Node.js Software Engineer")
        assert handoff.role_key("Alignerr", "Software Engineer (AI Training) - Remote Contract") == \
               handoff.role_key("Alignerr", "Software Engineer (AI Training)")

    def test_meaningful_dash_segment_preserved(self):
        # "- Ads" is a real team/scope, not a decoration — must stay distinct.
        assert handoff.role_key("Temu", "Software Engineer - Ads") != \
               handoff.role_key("Temu", "Software Engineer")


class TestParenSubtitleMatching:
    """A parenthetical SUBTITLE on one side only must not defeat dedup
    (real miss: log 'Software Engineer - Ads (SEM Infrastructure)' vs queue
    'Software Engineer - Ads') — but two CONFLICTING qualifiers still mean
    two distinct roles."""

    def _tracked(self, company, role):
        return handoff.TrackedRole(
            key=handoff.role_key(company, role), company=company, role=role, status="applied")

    def _queue(self, company, role):
        return handoff.QueueRole(num="1", score=4.0, company=company, role=role,
                                 url="https://www.linkedin.com/jobs/view/9")

    def test_subtitle_on_log_side_still_deduped(self):
        tracker = [self._tracked("Temu", "Software Engineer - Ads (SEM Infrastructure)")]
        items = handoff.build_work_order([self._queue("Temu", "Software Engineer - Ads")], tracker)
        assert items == []

    def test_subtitle_on_queue_side_still_deduped(self):
        tracker = [self._tracked("Temu", "Software Engineer - Ads")]
        items = handoff.build_work_order(
            [self._queue("Temu", "Software Engineer - Ads (SEM Infrastructure)")], tracker)
        assert items == []

    def test_conflicting_qualifiers_stay_distinct(self):
        tracker = [self._tracked("Acme", "Software Engineer (Backend)")]
        items = handoff.build_work_order([self._queue("Acme", "Software Engineer (Frontend)")], tracker)
        assert len(items) == 1

    def test_ready_form_cousin_is_emitted_fresh_not_dropped(self):
        # A ready-to-submit form is matched on its EXACT key only; a queue title
        # re-worded since the form was filled used to hit the fuzzy matcher and
        # vanish — neither re-emitted nor counted as excluded. It is fresh now.
        ready = handoff.TrackedRole(key=handoff.role_key("Acme", "SWE"), company="Acme",
                                    role="SWE", status=handoff.READY_STATUS)
        items = handoff.build_work_order([self._queue("Acme", "SWE (Remote)")], [ready])
        assert [(i.role, i.resume_from, i.status) for i in items] == [("SWE (Remote)", "", "")]
        # The exact key still comes back ready, and an excluded cousin still dedups.
        (item,) = handoff.build_work_order([self._queue("Acme", "SWE")], [ready])
        assert item.resume_from == handoff.READY_STATUS
        assert handoff.build_work_order(
            [self._queue("Acme", "SWE (Remote)")], [self._tracked("Acme", "SWE")]) == []


class TestBoardOf:
    @pytest.mark.parametrize("url,expected", [
        ("https://www.linkedin.com/jobs/view/123", "linkedin"),
        ("https://www.indeed.com/viewjob?jk=abc", "indeed"),
        # Every other JobSpy site is now its own board (was "other").
        ("https://www.glassdoor.com/job-listing/abc", "glassdoor"),
        ("https://www.glassdoor.co.uk/job-listing/abc", "glassdoor"),  # any TLD
        ("https://www.ziprecruiter.com/jobs/abc", "zip_recruiter"),    # JobSpy enum spelling
        ("https://www.bayt.com/en/job/abc", "bayt"),
        ("https://www.naukri.com/job-listings-abc", "naukri"),
        ("https://bdjobs.com/jobdetails?id=abc", "bdjobs"),
        ("https://www.workatastartup.com/jobs/94300", "waas"),
        # Unrecognized domains (incl. Google-sourced employer/ATS URLs) → catch-all.
        ("https://boards.greenhouse.io/acme/jobs/1", "other"),
        ("https://example.com/careers/1", "other"),
    ])
    def test_board_of(self, url, expected):
        assert handoff.board_of(url) == expected

    def test_known_boards_covers_jobspy_sites(self):
        # KNOWN_BOARDS is the vocabulary the CLI/UI expose and every value
        # board_of() can emit; it must cover the JobSpy sites we tag by URL.
        assert {"linkedin", "indeed", "glassdoor", "zip_recruiter",
                "bayt", "naukri", "bdjobs"} <= handoff.KNOWN_BOARDS
        assert "other" in handoff.KNOWN_BOARDS          # the catch-all session
        assert "both" not in handoff.KNOWN_BOARDS       # "both" is a selector, not a board

    def test_board_labels_cover_known_boards(self):
        # Every board board_of() can emit needs a human label — else the raw tag
        # (e.g. "zip_recruiter") leaks into work-order headers and kickoff prompts.
        # Guards the label table from drifting when a new site is added.
        missing = [b for b in handoff.KNOWN_BOARDS if b not in handoff._BOARD_LABELS]
        assert not missing, f"KNOWN_BOARDS with no _BOARD_LABELS entry: {missing}"


# ── 2. Parsing JOB_LOG.md ──────────────────────────────────────────────────────
class TestParseJobLog:
    def test_applied_table_rows(self):
        tracked = handoff.parse_job_log(SAMPLE_JOB_LOG)
        by_key = _tracked_by_key(tracked)
        ryan = by_key[handoff.role_key("Ryan", "Full Stack AI Engineer")]
        assert ryan.status == "applied"
        assert ryan.board == "indeed"
        assert ryan.date == "2026-07-02"
        temu = by_key[handoff.role_key("Temu", "Software Engineer - Ads")]
        assert temu.status == "applied"
        assert temu.board == "linkedin"

    def test_waas_submitted_vs_drafted(self):
        by_key = _tracked_by_key(handoff.parse_job_log(SAMPLE_JOB_LOG))
        corgi = by_key[handoff.role_key("Corgi Insurance", "Software Engineer")]
        assert corgi.status == "applied"        # note says SUBMITTED
        assert corgi.board == "waas"
        draftco = by_key[handoff.role_key("Draftco", "Product Engineer")]
        assert draftco.status == "drafted"      # note is not SUBMITTED

    @pytest.mark.parametrize("person", ["me", "you", "Jordan", "Thomas"])
    def test_needs_person_is_handoff(self, person):
        log = f"## Needs {person}\n- **Example Labs — Engineer**: awaiting review."
        [role] = handoff.parse_job_log(log)
        assert role.key == handoff.role_key("Example Labs", "Engineer")
        assert role.status == "handoff"
        assert role.source == "needs_person"

    def test_needs_thomas_and_to_finish_are_handoff(self):
        by_key = _tracked_by_key(handoff.parse_job_log(SAMPLE_JOB_LOG))
        assert by_key[handoff.role_key("micro1", "Software Engineer, micro Platforms")].status == "handoff"
        assert by_key[handoff.role_key("JPMorganChase", "Experienced Software Engineer, Java/Python")].status == "handoff"

    def test_struck_through_bullet_not_emitted_as_handoff(self):
        # GEICO is struck through (resolved) in To-finish; it must not show up as
        # an open handoff. (It would be in the Applied table in the real log.)
        by_key = _tracked_by_key(handoff.parse_job_log(SAMPLE_JOB_LOG))
        geico = by_key.get(handoff.role_key("GEICO", "Solutions Engineer II - Networking"))
        assert geico is None or geico.status != "handoff"

    def test_skip_bold_pair_extracted(self):
        by_key = _tracked_by_key(handoff.parse_job_log(SAMPLE_JOB_LOG))
        assert by_key[handoff.role_key("Falconer", "Software Engineer, Full-Stack")].status == "skipped"

    def test_prose_mention_is_not_a_skip(self):
        # "Crogl" is named in a non-bold sentence; it must not be marked skipped.
        tracked = handoff.parse_job_log(SAMPLE_JOB_LOG)
        crogl_key = handoff.role_key("Crogl", "AI Engineer")
        assert all(t.key != crogl_key for t in tracked)

    def test_skip_verdict_bullet_outside_skip_section(self):
        # Real JOB_LOG pattern: session-run sections (heading has no "skip")
        # full of bold-pair bullets that END with an explicit verdict. Only an
        # explicit verdict counts — a plain descriptive bullet stays untracked.
        log = (
            "# Log\n\n"
            "### LinkedIn + Indeed run (2026-07-01, session 3)\n"
            "- **Speechify — Software Engineer, Platform** (Remote): requires GCP. "
            "Skip — GCP specialty gap.\n"
            "- **Rice University — Software Engineer III** (Remote): expired on Indeed "
            "— would've been a great match. Moot.\n"
            "- **Blackhawk Network — Software Engineer** (Coppell TX): JD stub, unable "
            "to evaluate despite the promising location — worth a retry.\n"
        )
        by_key = _tracked_by_key(handoff.parse_job_log(log))
        assert by_key[handoff.role_key("Speechify", "Software Engineer, Platform")].status == "skipped"
        assert by_key[handoff.role_key("Rice University", "Software Engineer III")].status == "skipped"
        # "worth a retry" bullet has no skip/expired verdict → must stay fresh.
        assert handoff.role_key("Blackhawk Network", "Software Engineer") not in by_key


# ── 3. Reconcile + writeback ───────────────────────────────────────────────────
class TestReconcile:
    def test_precedence_applied_beats_skipped(self):
        skipped = handoff.TrackedRole(key="acme::se", company="Acme", role="SE", status="skipped")
        applied = handoff.TrackedRole(key="acme::se", company="Acme", role="SE", status="applied")
        merged = handoff.merge_tracked([skipped], [applied])
        assert len(merged) == 1
        assert merged[0].status == "applied"

    def test_reconcile_seeds_tracker_from_log(self):
        tracked = handoff.reconcile(SAMPLE_JOB_LOG, existing=[])
        statuses = {t.key: t.status for t in tracked}
        assert statuses[handoff.role_key("Ryan", "Full Stack AI Engineer")] == "applied"
        assert statuses[handoff.role_key("Falconer", "Software Engineer, Full-Stack")] == "skipped"

    def test_writeback_folds_into_tracker(self, tmp_path):
        wo = tmp_path / handoff.WORK_ORDER_JSONL
        wo.write_text(
            json.dumps({"rank": 1, "company": "Crogl", "role": "AI Engineer",
                        "url": "https://www.linkedin.com/jobs/view/7", "status": "applied"}) + "\n" +
            json.dumps({"rank": 2, "company": "Oddball", "role": "Backend Engineer",
                        "url": "https://www.indeed.com/viewjob?jk=a8", "status": "skip:on-site only"}) + "\n",
            encoding="utf-8",
        )
        writeback = handoff.load_writeback(wo)
        by_key = _tracked_by_key(writeback)
        assert by_key[handoff.role_key("Crogl", "AI Engineer")].status == "applied"
        oddball = by_key[handoff.role_key("Oddball", "Backend Engineer")]
        assert oddball.status == "skipped"
        assert "on-site" in oddball.reason

    def test_tracker_roundtrip(self, tmp_path):
        path = tmp_path / handoff.DEFAULT_TRACKER_NAME
        roles = handoff.reconcile(SAMPLE_JOB_LOG, existing=[])
        handoff.write_tracker(path, roles)
        reloaded = handoff.load_tracker(path)
        assert {t.key for t in reloaded} == {t.key for t in roles}
        assert {t.key: t.status for t in reloaded} == {t.key: t.status for t in roles}

    def test_tracker_roundtrip_keeps_the_claim_stamp(self, tmp_path):
        # A claim's TTL clock lives in `date` (#178): a write/load cycle must
        # hand it back exactly, or every run would restart or lose the clock.
        claim = handoff.TrackedRole(
            key=handoff.role_key("Acme", "SWE"), company="Acme", role="SWE",
            status="claimed", date="2026-11-01T08:00:00+00:00", source="writeback")
        path = tmp_path / handoff.DEFAULT_TRACKER_NAME
        handoff.write_tracker(path, [claim])
        assert handoff.load_tracker(path) == [claim]

    def test_load_tracker_missing_file_is_empty(self, tmp_path):
        assert handoff.load_tracker(tmp_path / "nope.jsonl") == []


# ── 4. Work-order ──────────────────────────────────────────────────────────────
class TestNoResumeBase:
    """#213: every row told the agent to start from `content_adhoc` or
    `content_standard`, two résumés of the maintainer's own that no copy has,
    chosen by an engineering-title pattern whatever the person's field."""

    def test_nothing_the_agent_reads_names_one(self, tmp_path):
        queue = tmp_path / "queue.jsonl"
        queue.write_text(json.dumps({
            "num": "1", "score": 4.5, "company": "Mercy", "role": "Mobile Phlebotomist",
            "url": "https://www.linkedin.com/jobs/view/1", "status": "Evaluated"}) + "\n",
            encoding="utf-8")
        out = tmp_path / "out"
        assert handoff.run(queue_path=queue, out_dir=out) == 0
        jsonl, md = handoff.work_order_paths(out, "linkedin")
        read = {"row": jsonl.read_text(encoding="utf-8"),
                "table and header": md.read_text(encoding="utf-8"),
                "kickoff": handoff.session_summaries(out)[0]["kickoff"]}
        assert "Phlebotomist" in read["row"] and "Phlebotomist" in read["table and header"]
        named = re.compile(r"resume[_ ]base|suggested base|content_(adhoc|standard)", re.I)
        assert {k: m.group() for k, v in read.items() if (m := named.search(v))} == {}


class TestBuildWorkOrder:
    def test_excludes_touched_and_ranks_by_score(self, queue_file):
        queue = handoff.load_queue(queue_file)
        tracker = handoff.reconcile(SAMPLE_JOB_LOG, existing=[])
        items = handoff.build_work_order(queue, tracker, board="both")
        companies = [i.company for i in items]
        # Only the four genuinely-fresh roles survive, best score first.
        assert companies == ["Curri", "Crogl", "Oddball", "Solugenix"]
        assert [i.rank for i in items] == [1, 2, 3, 4]
        assert all(i.status == "" for i in items)

    def test_board_filter(self, queue_file):
        queue = handoff.load_queue(queue_file)
        tracker = handoff.reconcile(SAMPLE_JOB_LOG, existing=[])
        li = handoff.build_work_order(queue, tracker, board="linkedin")
        assert {i.company for i in li} == {"Curri", "Crogl"}
        assert all(i.board == "linkedin" for i in li)
        ind = handoff.build_work_order(queue, tracker, board="indeed")
        assert {i.company for i in ind} == {"Oddball", "Solugenix"}

    def test_limit(self, queue_file):
        queue = handoff.load_queue(queue_file)
        tracker = handoff.reconcile(SAMPLE_JOB_LOG, existing=[])
        items = handoff.build_work_order(queue, tracker, limit=2)
        assert [i.company for i in items] == ["Curri", "Crogl"]


def _multi_site_queue():
    """A fresh (untouched) queue spanning several sites: 2 linkedin, 2 indeed,
    1 glassdoor, 1 zip_recruiter, and 1 unrecognized domain (→ other)."""
    rows = [
        ("Curri", "Software Engineer", 4.7, "https://www.linkedin.com/jobs/view/1"),
        ("Crogl", "AI Engineer", 4.6, "https://www.linkedin.com/jobs/view/2"),
        ("Oddball", "Backend Engineer", 4.4, "https://www.indeed.com/viewjob?jk=a1"),
        ("Solugenix", "Full Stack Engineer", 3.8, "https://www.indeed.com/viewjob?jk=a2"),
        ("Glasso", "Platform Engineer", 4.5, "https://www.glassdoor.com/job-listing/x"),
        ("Zippy", "Software Engineer", 4.1, "https://www.ziprecruiter.com/jobs/z"),
        ("Mystery", "AI Engineer", 4.0, "https://boards.greenhouse.io/mystery/jobs/9"),
    ]
    return [handoff.QueueRole(num=str(i + 1), score=s, company=c, role=r,
                              url=u, status="Evaluated")
            for i, (c, r, s, u) in enumerate(rows)]


class TestBuildSessions:
    """The generalization: instead of one board-filtered work-order, partition
    the fresh queue into one session per site the scraper searches from."""

    def test_partitions_by_site(self):
        sessions = handoff.build_sessions(_multi_site_queue(), [])
        assert set(sessions) == {"linkedin", "indeed", "glassdoor",
                                 "zip_recruiter", "other"}
        for board, items in sessions.items():
            assert all(i.board == board for i in items)

    def test_unknown_domain_lands_in_other(self):
        sessions = handoff.build_sessions(_multi_site_queue(), [])
        assert {i.company for i in sessions["other"]} == {"Mystery"}

    def test_ranks_renumbered_per_session(self):
        sessions = handoff.build_sessions(_multi_site_queue(), [])
        # Each session is independently ranked 1..N, best score first.
        assert [i.rank for i in sessions["linkedin"]] == [1, 2]
        assert [i.company for i in sessions["linkedin"]] == ["Curri", "Crogl"]
        assert [i.rank for i in sessions["indeed"]] == [1, 2]
        assert [i.company for i in sessions["indeed"]] == ["Oddball", "Solugenix"]

    def test_every_fresh_role_in_exactly_one_session(self):
        queue = _multi_site_queue()
        sessions = handoff.build_sessions(queue, [])
        keys = [handoff.role_key(i.company, i.role)
                for items in sessions.values() for i in items]
        assert len(keys) == len(queue)          # nothing dropped
        assert len(set(keys)) == len(keys)      # nothing duplicated across sessions

    def test_limit_is_per_session(self):
        # limit=1 caps EACH session at its single best role, not 1 role total.
        sessions = handoff.build_sessions(_multi_site_queue(), [], limit=1)
        assert all(len(items) == 1 for items in sessions.values())
        assert sessions["linkedin"][0].company == "Curri"   # the site's top score
        assert sessions["indeed"][0].company == "Oddball"

    @pytest.mark.parametrize("limit", [0, -3, None])
    def test_non_positive_limit_means_no_limit(self, limit):
        sessions = handoff.build_sessions(_multi_site_queue(), [], limit=limit)
        assert len(sessions["linkedin"]) == 2

    def test_touched_roles_excluded_from_sessions(self):
        # A role already in the tracker (any site) never appears in a session.
        tracker = [handoff.TrackedRole(
            key=handoff.role_key("Curri", "Software Engineer"),
            company="Curri", role="Software Engineer", status="applied")]
        sessions = handoff.build_sessions(_multi_site_queue(), tracker)
        assert "Curri" not in {i.company for items in sessions.values() for i in items}


class TestRender:
    def test_jsonl_lines_parse_with_expected_keys(self, queue_file):
        queue = handoff.load_queue(queue_file)
        tracker = handoff.reconcile(SAMPLE_JOB_LOG, existing=[])
        items = handoff.build_work_order(queue, tracker)
        lines = handoff.render_work_order_jsonl(items).strip().splitlines()
        assert len(lines) == 4
        first = json.loads(lines[0])
        assert {"rank", "company", "role", "board", "url", "score", "status"} <= set(first)

    def test_md_is_agent_agnostic_and_lists_roles(self, queue_file):
        queue = handoff.load_queue(queue_file)
        tracker = handoff.reconcile(SAMPLE_JOB_LOG, existing=[])
        md = handoff.render_work_order_md(
            handoff.build_work_order(queue, tracker), total_queue=len(queue), touched=len(tracker)
        )
        assert "Curri" in md and "Solugenix" in md
        # Must not hard-code a specific browser agent (template ships to everyone).
        assert "cowork" not in md.lower()

    def test_md_for_a_site_names_that_sites_file(self):
        items = handoff.build_sessions(_multi_site_queue(), [])["linkedin"]
        md = handoff.render_work_order_md(items, board="linkedin",
                                          total_queue=7, touched=0)
        # The writeback legend must point at THIS site's file, not the generic one.
        assert "next-roles-linkedin.jsonl" in md
        assert "linkedin" in md.lower()
        assert "cowork" not in md.lower()          # still agent-agnostic

    def test_kickoff_prompt_names_site_files(self, tmp_path):
        wo = handoff.work_order_paths(tmp_path, "linkedin")[0]
        assert wo.name == "next-roles-linkedin.jsonl"
        prompt = handoff.kickoff_prompt(wo, board="linkedin")
        assert "next-roles-linkedin.jsonl" in prompt
        assert "next-roles-linkedin.md" in prompt   # human-readable sibling
        assert "cowork" not in prompt.lower()

    def test_kickoff_prompt_names_absolute_paths(self, tmp_path, monkeypatch):
        """A relative path in the prompt re-resolves against the AGENT's cwd.
        With several copies of this repo on one machine that fails silently and
        plausibly: the agent finds another copy's bootstrapped-but-empty
        output/handoff/, reports "nothing to work", and offers a remedy — no
        error anywhere. So the prompt names absolute paths whatever it was
        given."""
        monkeypatch.chdir(tmp_path)
        rel = Path("output/handoff/next-roles-indeed.jsonl")
        prompt = handoff.kickoff_prompt(rel, board="indeed")

        for suffix in ("next-roles-indeed.jsonl", "next-roles-indeed.md",
                       handoff.HANDOFF_PROFILE):
            want = str((tmp_path / "output" / "handoff" / suffix).resolve())
            assert want in prompt, suffix
        # and nothing left bare: the writeback contract names the file too
        assert f" {rel}" not in prompt


# ── 5. Tailoring enrichment ────────────────────────────────────────────────────
class TestEnrichment:
    """Optional work-order enrichment: pre-tailor a candidate-named resume per
    row (reusing pipeline.resume_tailor) so the hand-off ships ready-to-upload
    files. Tailoring failures must never drop or block a row."""

    def _fresh_items(self, queue_file):
        queue = handoff.load_queue(queue_file)
        tracker = handoff.reconcile(SAMPLE_JOB_LOG, existing=[])
        return handoff.build_work_order(queue, tracker)

    def test_tailors_rows_at_or_above_threshold(self, queue_file):
        items = self._fresh_items(queue_file)
        calls = []

        def fake_tailor(item):
            calls.append(item.company)
            return f"career-ops/output/{item.company} - resume.pdf"

        handoff.enrich_with_resumes(items, fake_tailor, min_score=4.0)
        # Curri 4.7, Crogl 4.6, Oddball 4.4 clear 4.0; Solugenix 3.8 does not.
        assert calls == ["Curri", "Crogl", "Oddball"]
        by_company = {i.company: i for i in items}
        assert by_company["Curri"].resume_pdf.endswith("Curri - resume.pdf")
        assert by_company["Solugenix"].resume_pdf == ""

    def test_tailor_failure_keeps_the_row(self, queue_file):
        items = self._fresh_items(queue_file)

        def flaky_tailor(item):
            if item.company == "Crogl":
                raise RuntimeError("LLM unavailable")
            return None  # tailor declined (e.g. no resume.docx) — also fine

        handoff.enrich_with_resumes(items, flaky_tailor, min_score=4.0)
        assert [i.company for i in items] == ["Curri", "Crogl", "Oddball", "Solugenix"]
        assert all(i.resume_pdf == "" for i in items)

    def test_jsonl_carries_resume_pdf(self, queue_file):
        items = self._fresh_items(queue_file)
        handoff.enrich_with_resumes(items, lambda i: f"{i.company}.pdf", min_score=4.0)
        lines = handoff.render_work_order_jsonl(items).strip().splitlines()
        first = json.loads(lines[0])
        assert first["resume_pdf"] == "Curri.pdf"


# ── 6. CLI ─────────────────────────────────────────────────────────────────────
class TestMain:
    def test_main_writes_tracker_and_per_site_work_orders(self, tmp_path, queue_file):
        job_log = tmp_path / "JOB_LOG.md"
        job_log.write_text(SAMPLE_JOB_LOG, encoding="utf-8")
        out_dir = tmp_path / "handoff"
        tracker = tmp_path / handoff.DEFAULT_TRACKER_NAME

        rc = handoff.main([
            "--queue", str(queue_file),
            "--job-log", str(job_log),
            "--tracker", str(tracker),
            "--out-dir", str(out_dir),
        ])
        assert rc == 0
        assert tracker.exists()

        def companies(board):
            jsonl, md = handoff.work_order_paths(out_dir, board)
            assert jsonl.exists() and md.exists()
            return [json.loads(l)["company"]
                    for l in jsonl.read_text(encoding="utf-8").splitlines() if l.strip()]

        # One session per site, each ranked best-first (queue_file: Curri/Crogl
        # are LinkedIn, Oddball/Solugenix are Indeed).
        assert companies("linkedin") == ["Curri", "Crogl"]
        assert companies("indeed") == ["Oddball", "Solugenix"]
        # Applied/handoff/skipped roles must be absent from every session.
        allc = companies("linkedin") + companies("indeed")
        for gone in ("Ryan", "Temu", "JPMorganChase", "micro1", "Falconer"):
            assert gone not in allc

    def test_main_is_rerunnable_and_idempotent(self, tmp_path, queue_file):
        job_log = tmp_path / "JOB_LOG.md"
        job_log.write_text(SAMPLE_JOB_LOG, encoding="utf-8")
        out_dir = tmp_path / "handoff"
        tracker = tmp_path / handoff.DEFAULT_TRACKER_NAME
        args = ["--queue", str(queue_file), "--job-log", str(job_log),
                "--tracker", str(tracker), "--out-dir", str(out_dir)]
        li = handoff.work_order_paths(out_dir, "linkedin")[0]
        assert handoff.main(args) == 0
        first = li.read_text(encoding="utf-8")
        assert handoff.main(args) == 0
        assert li.read_text(encoding="utf-8") == first

    def test_main_bootstrap_dir_seeds_without_a_queue(self, tmp_path):
        # The setup-script entrypoint: create + seed the handoff dir with no queue,
        # no career-ops, no work-order build.
        out = tmp_path / "handoff"
        rc = handoff.main(["--bootstrap-dir", "--out-dir", str(out)])
        assert rc == 0
        assert (out / handoff.HANDOFF_README).exists()
        # It bootstraps only — no work-order files written.
        assert not handoff.work_order_paths(out, "linkedin")[0].exists()


# ── 7. Code-review regressions (2026-07-03 review round) ──────────────────────
class TestQualifierPreservedFromProse:
    """Review bug: _truncate_role cut at " (" for bold-pair bullets, so a logged
    skip of "SE (Backend)" swallowed the sibling "SE (Frontend)" via the fuzzy
    matcher's one-sided rule. Bold already bounds the role — no paren cut."""

    LOG = (
        "# Log\n\n"
        "### Skipped this run\n"
        "- **Acme — Software Engineer (Backend)** (LinkedIn, on-site): office only. Skip.\n"
    )

    def test_bold_pair_keeps_qualifier(self):
        by_key = _tracked_by_key(handoff.parse_job_log(self.LOG))
        assert handoff.role_key("Acme", "Software Engineer (Backend)") in by_key

    def test_sibling_qualifier_role_stays_fresh(self):
        tracker = handoff.parse_job_log(self.LOG)
        queue = [
            handoff.QueueRole(num="1", score=4.0, company="Acme",
                              role="Software Engineer (Backend)",
                              url="https://www.linkedin.com/jobs/view/1"),
            handoff.QueueRole(num="2", score=4.0, company="Acme",
                              role="Software Engineer (Frontend)",
                              url="https://www.linkedin.com/jobs/view/2"),
        ]
        items = handoff.build_work_order(queue, tracker)
        assert [i.role for i in items] == ["Software Engineer (Frontend)"]


class TestDecorationStripIsStateCodeExact:
    """Review bug: the city-decoration rule ran under IGNORECASE, so any
    trailing "- Word, Xy" scope ("- NLP, ML", "- React, UI") peeled like a city
    tag and merged distinct roles. Only real US state codes peel."""

    @pytest.mark.parametrize("role,base", [
        ("Software Engineer - NLP, ML", "Software Engineer"),
        ("Software Engineer - React, UI", "Software Engineer"),
        ("Platform Engineer - Kubernetes, Go", "Platform Engineer"),
    ])
    def test_tech_scope_segments_survive(self, role, base):
        assert handoff.norm_role(role) != handoff.norm_role(base)

    def test_real_state_tags_still_peel(self):
        assert handoff.norm_role("Software Engineer, Platform - Tempe, AZ, USA") == \
               handoff.norm_role("Software Engineer, Platform")
        assert handoff.norm_role("SWE - Fort Collins, CO") == handoff.norm_role("SWE")


class TestEnrichEveryRowAtTheLine:
    """Each posting's résumé has a file of its own (its apply kit), so two roles
    at one company are both tailored. The cache used to be company-keyed and
    only the best row per company got a file, the sibling left to the agent."""

    def _items(self):
        return [
            handoff.WorkOrderItem(rank=1, num="1", score=4.8, company="JPMC",
                                  role="SWE III - AWS", board="indeed", url="u1"),
            handoff.WorkOrderItem(rank=2, num="2", score=4.6, company="JPMC",
                                  role="SWE III - Java", board="indeed", url="u2"),
            handoff.WorkOrderItem(rank=3, num="3", score=4.5, company="Acme",
                                  role="Backend Engineer", board="linkedin", url="u3"),
            handoff.WorkOrderItem(rank=4, num="4", score=3.5, company="Acme",
                                  role="Intern", board="linkedin", url="u4"),
        ]

    def test_two_roles_at_one_company_each_get_their_own(self):
        items = self._items()
        calls = []
        handoff.enrich_with_resumes(items, lambda i: calls.append(i.url) or f"{i.url}.pdf",
                                    min_score=4.0)
        assert calls == ["u1", "u2", "u3"]             # every row at the line, none below
        assert [i.resume_pdf for i in items] == ["u1.pdf", "u2.pdf", "u3.pdf", ""]

    def test_two_openings_on_one_careers_page_each_get_their_own(self):
        """A careers page two openings share is two kits (the role is in the
        key), so both are tailored."""
        page = "https://careers.acme.example/jobs"
        items = [handoff.WorkOrderItem(rank=n, num=str(n), score=s, company="Acme", role=r,
                                       board="other", url=u)
                 for n, (s, r, u) in enumerate([(4.8, "Backend", page), (4.6, "Data", page + "/"),
                                                (4.5, "QA", page + "/qa")], start=1)]
        handoff.enrich_with_resumes(items, lambda i: f"{i.role}.pdf", min_score=4.0)
        assert [i.resume_pdf for i in items] == ["Backend.pdf", "Data.pdf", "QA.pdf"]

    def test_two_rows_naming_one_kit_get_one_file(self):
        """A job board's posting listed twice is one kit folder whatever the
        rows' titles: building both would alias one file, so the best-ranked
        row gets it."""
        post = "https://www.linkedin.com/jobs/view/42"
        items = [handoff.WorkOrderItem(rank=n, num=str(n), score=s, company="Acme", role=r,
                                       board="linkedin", url=u)
                 for n, (s, r, u) in enumerate([(4.8, "Backend", post),
                                                (4.6, "Backend Engineer", post + "/?refId=x"),
                                                (4.5, "QA", "https://www.linkedin.com/jobs/view/43")],
                                               start=1)]
        handoff.enrich_with_resumes(items, lambda i: f"{i.role}.pdf", min_score=4.0)
        assert [i.resume_pdf for i in items] == ["Backend.pdf", "", "QA.pdf"]

    def test_the_tailor_builds_into_each_postings_kit(self, tmp_path, monkeypatch):
        """The real tailor adapter, with the build stood in: the two JPMC roles
        land in two kit folders."""
        from pipeline import kit_files, resume_build, resume_content
        co = tmp_path / "career-ops"
        handoff_dir = tmp_path / "handoff"
        handoff_dir.mkdir()
        (handoff_dir / handoff.HANDOFF_PROFILE).write_text("# Pat\n## Role fact bank\nX",
                                                           encoding="utf-8")
        monkeypatch.setattr(resume_content, "render_tools_missing", lambda: "")
        monkeypatch.setattr("pipeline.screen.fetch_and_classify",      # no network in tests
                            lambda *a, **k: ("uncertain", "offline", ""))

        def build(profile_md, jd, out_dir, **kw):
            pdf = tmp_path / f"built-{len(list(tmp_path.glob('built-*')))}.pdf"
            pdf.write_bytes(b"%PDF")
            return resume_build.BuildResult(pdf=pdf, scale=1.0, fit=None), ""
        monkeypatch.setattr(resume_content, "_build", build)
        items = [handoff.WorkOrderItem(rank=1, num="1", score=4.8, company="JPMC", role="AWS",
                                       board="linkedin", url="https://www.linkedin.com/jobs/view/1"),
                 handoff.WorkOrderItem(rank=2, num="2", score=4.6, company="JPMC", role="Java",
                                       board="linkedin", url="https://www.linkedin.com/jobs/view/2")]
        handoff.enrich_with_resumes(items, handoff._make_tailor_fn(co, handoff_dir), min_score=4.0)
        assert [Path(i.resume_pdf) for i in items] == [
            kit_files.kit_dir(co, i.url, i.role) / kit_files.RESUME_PDF for i in items]
        assert items[0].resume_pdf != items[1].resume_pdf


class TestTheTailorLineIsTheKits:
    def test_run_tailors_by_the_apply_kits_line(self, tmp_path, monkeypatch, queue_file):
        """--handoff-tailor and an apply kit tailor by one line, read in one
        place (apply_kit.tailor_line)."""
        from pipeline import apply_kit
        seen = []
        monkeypatch.setattr(apply_kit, "tailor_line", lambda: 4.65)
        monkeypatch.setattr(handoff, "_make_tailor_fn", lambda co, out: lambda item: None)
        monkeypatch.setattr(handoff, "enrich_with_resumes",
                            lambda items, fn, *, min_score, workers: seen.append(min_score))
        handoff.run(queue_path=queue_file, out_dir=tmp_path / "out", tailor=True,
                    career_ops=tmp_path / "co")
        assert seen == [4.65]

    @pytest.mark.parametrize("missing", ["pipeline.apply_kit", "pipeline.resume_build"])
    def test_a_machine_without_the_resume_stack_still_gets_its_work_order(
            self, tmp_path, monkeypatch, queue_file, capsys, missing):
        """--handoff-tailor without python-docx is a work-order without résumé
        files, said once. The line's import sat outside that guard, so a
        machine without the stack got a traceback and no work-order at all."""
        import sys
        import pipeline
        monkeypatch.setitem(sys.modules, missing, None)          # "No module named …"
        monkeypatch.delattr(pipeline, missing.split(".")[1], raising=False)
        out = tmp_path / "out"
        assert handoff.run(queue_path=queue_file, out_dir=out, tailor=True,
                           career_ops=tmp_path / "co") == 0
        assert "--tailor unavailable" in capsys.readouterr().out
        assert list(out.glob("next-roles-*.jsonl"))


class TestActedOnQueueStatusesExcluded:
    """Review bug: only Applied/Rejected were filtered; Interview/Offer/
    Discarded/SKIP queue rows re-entered the work-order."""

    @pytest.mark.parametrize("status", ["Interview", "Offer", "Discarded", "SKIP"])
    def test_acted_on_row_excluded(self, status):
        queue = [handoff.QueueRole(num="1", score=4.5, company="Acme", role="SWE",
                                   url="https://www.linkedin.com/jobs/view/1", status=status)]
        assert handoff.build_work_order(queue, []) == []

    def test_evaluated_row_included(self):
        queue = [handoff.QueueRole(num="1", score=4.5, company="Acme", role="SWE",
                                   url="https://www.linkedin.com/jobs/view/1", status="Evaluated")]
        assert len(handoff.build_work_order(queue, [])) == 1


class TestLateWritebackFold:
    """Review bug: statuses an agent wrote into next-roles.jsonl DURING a long
    enrichment were clobbered by the final overwrite and their roles re-emitted
    status-empty. A second read right before writing folds + drops them."""

    def test_late_statuses_drop_rows_and_reach_tracker(self, tmp_path):
        wo = tmp_path / handoff.WORK_ORDER_JSONL
        wo.write_text(json.dumps({
            "rank": 1, "company": "Acme", "role": "SWE",
            "url": "https://www.linkedin.com/jobs/view/1", "status": "applied",
        }) + "\n", encoding="utf-8")
        items = [
            handoff.WorkOrderItem(rank=1, num="1", score=4.5, company="Acme", role="SWE",
                                  board="linkedin", url="https://www.linkedin.com/jobs/view/1"),
            handoff.WorkOrderItem(rank=2, num="2", score=4.0, company="Globex", role="Dev",
                                  board="indeed", url="https://www.indeed.com/viewjob?jk=b"),
        ]
        kept, late = handoff.drop_late_writeback(items, tmp_path)
        assert [i.company for i in kept] == ["Globex"]
        assert [i.rank for i in kept] == [1]      # ranks renumbered
        assert {t.key for t in late} == {handoff.role_key("Acme", "SWE")}

    def test_no_writeback_is_noop(self, tmp_path):
        items = [handoff.WorkOrderItem(rank=1, num="1", score=4.5, company="Acme", role="SWE",
                                       board="linkedin", url="u")]
        kept, late = handoff.drop_late_writeback(items, tmp_path)
        assert kept == items and late == []

    def test_late_status_in_per_site_file_is_caught(self, tmp_path):
        # The status now lands in a per-site file (next-roles-<board>.jsonl), not
        # the legacy combined file — drop_late_writeback must read them all.
        handoff.work_order_paths(tmp_path, "linkedin")[0].write_text(json.dumps({
            "company": "Acme", "role": "SWE",
            "url": "https://www.linkedin.com/jobs/view/1", "status": "applied",
        }) + "\n", encoding="utf-8")
        items = [
            handoff.WorkOrderItem(rank=1, num="1", score=4.5, company="Acme", role="SWE",
                                  board="linkedin", url="https://www.linkedin.com/jobs/view/1"),
            handoff.WorkOrderItem(rank=2, num="2", score=4.0, company="Globex", role="Dev",
                                  board="indeed", url="https://www.indeed.com/viewjob?jk=b"),
        ]
        kept, late = handoff.drop_late_writeback(items, tmp_path)
        assert [i.company for i in kept] == ["Globex"]
        assert [i.rank for i in kept] == [1]      # ranks renumbered
        assert {t.key for t in late} == {handoff.role_key("Acme", "SWE")}


class TestLoadAllWriteback:
    """Writeback can arrive in any per-site file — and, right after the upgrade,
    still in the legacy combined next-roles.jsonl an agent hasn't finished.
    load_all_writeback unions them all so no status is lost."""

    def test_unions_per_site_and_legacy_files(self, tmp_path):
        handoff.work_order_paths(tmp_path, "linkedin")[0].write_text(json.dumps({
            "company": "Acme", "role": "SWE",
            "url": "https://www.linkedin.com/jobs/view/1", "status": "applied"}) + "\n",
            encoding="utf-8")
        handoff.work_order_paths(tmp_path, "indeed")[0].write_text(json.dumps({
            "company": "Globex", "role": "Dev",
            "url": "https://www.indeed.com/viewjob?jk=b", "status": "skip:onsite"}) + "\n",
            encoding="utf-8")
        # A pre-upgrade combined file an agent is still working.
        (tmp_path / handoff.WORK_ORDER_JSONL).write_text(json.dumps({
            "company": "Initech", "role": "Engineer",
            "url": "https://www.linkedin.com/jobs/view/3", "status": "handoff"}) + "\n",
            encoding="utf-8")
        wb = {t.key: t for t in handoff.load_all_writeback(tmp_path)}
        assert set(wb) == {
            handoff.role_key("Acme", "SWE"),
            handoff.role_key("Globex", "Dev"),
            handoff.role_key("Initech", "Engineer"),
        }
        assert wb[handoff.role_key("Globex", "Dev")].status == "skipped"  # skip:<reason> parsed

    def test_empty_dir_is_empty(self, tmp_path):
        assert handoff.load_all_writeback(tmp_path) == []


class TestQueueFromTracker:
    """Review gap: nothing in the repo produces evaluated-roles-by-score.jsonl,
    so --handoff dead-ended for template users. The tracker (applications.md,
    written by every --evaluate-batch run) is the default queue source when the
    jsonl export is absent."""

    TRACKER = (
        "# Applications Tracker\n\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 1 | 2026-06-01 | Acme | Engineer | 4.2/5 | Evaluated | X | [001](reports/001.md) | https://www.linkedin.com/jobs/view/1 — fit |\n"
        "| 2 | 2026-06-01 | Globex | Dev | 3.0/5 | Discarded | X | [002](reports/002.md) | https://example.com/2 — gone |\n"
        "| 3 | 2026-06-01 | Initech | SWE | 4.8/5 | Evaluated | X | [003](reports/003.md) | no url in notes |\n"
    )

    def _career_ops(self, tmp_path):
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(self.TRACKER, encoding="utf-8")
        return co

    def test_loads_evaluated_rows_with_urls(self, tmp_path):
        co = self._career_ops(tmp_path)
        rows = handoff.load_queue_from_tracker(co)
        assert [(r.company, r.score, r.status) for r in rows] == [("Acme", 4.2, "Evaluated")]
        assert rows[0].url == "https://www.linkedin.com/jobs/view/1"

    def test_run_falls_back_to_tracker_when_jsonl_missing(self, tmp_path):
        co = self._career_ops(tmp_path)
        out = tmp_path / "handoff"
        rc = handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co)
        assert rc == 0
        # Acme's posting is a LinkedIn URL → it lands in the LinkedIn session.
        lines = handoff.work_order_paths(out, "linkedin")[0].read_text(
            encoding="utf-8").strip().splitlines()
        assert [json.loads(l)["company"] for l in lines] == ["Acme"]

    def test_run_errors_when_neither_source_exists(self, tmp_path):
        rc = handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=tmp_path / "o",
                         career_ops=tmp_path / "no-career-ops")
        assert rc == 1

    SKIP_ROW = ("| 4 | 2026-06-01 | Hooli | Analyst | 4.9/5 | Evaluated | X | [004](reports/004.md) "
                "| https://www.linkedin.com/jobs/view/4 — Decision: Skip — SKIP weak |\n")

    def test_an_evaluator_skip_is_left_out_and_said(self, tmp_path, capsys):
        """#183: still Evaluated and the top score, but the evaluation decided
        Skip — the row's own mark, read by the tracker parser, flags it in the
        queue, and the work-order offers it as no fresh role."""
        co = self._career_ops(tmp_path)
        apps = co / "data" / "applications.md"
        apps.write_text(apps.read_text(encoding="utf-8") + self.SKIP_ROW, encoding="utf-8")
        queue = handoff.load_queue_from_tracker(co)
        assert [(r.company, r.skip_decided) for r in queue] == [("Acme", False), ("Hooli", True)]
        out = tmp_path / "handoff"
        assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co) == 0
        assert "[handoff] evaluator Skip: 1 of 2 queued roles not offered" in capsys.readouterr().out
        assert "Hooli" not in handoff.work_order_paths(out, "linkedin")[0].read_text(encoding="utf-8")
        # The header's counts add up: the Skip is in the 2 scored and said.
        md = handoff.work_order_paths(out, "linkedin")[1].read_text(encoding="utf-8")
        assert ("1 fresh LinkedIn roles (of 2 scored; 0 to finish, 0 excluded, "
                "1 the evaluation decided to Skip).") in md

    def test_the_skip_count_is_what_the_build_left_out(self, tmp_path, capsys):
        """A Skip already in role-status.jsonl is counted as excluded, and one
        whose form is filled comes back to finish — neither is one the Skip
        rule dropped, so neither is in the count the stage log and the header
        state."""
        co = self._career_ops(tmp_path)
        apps = co / "data" / "applications.md"
        extra = "".join(self.SKIP_ROW.replace("| 4 |", f"| {n} |").replace("Hooli", co_name)
                        .replace("view/4", f"view/{n}")
                        for n, co_name in ((5, "Umbrella"), (6, "Vandelay")))
        apps.write_text(apps.read_text(encoding="utf-8") + self.SKIP_ROW + extra, encoding="utf-8")
        queue = handoff.load_queue_from_tracker(co)
        tracked = [handoff.TrackedRole(key=handoff.role_key("Umbrella", "Analyst"), company="Umbrella",
                                       role="Analyst", status="applied"),
                   handoff.TrackedRole(key=handoff.role_key("Vandelay", "Analyst"), company="Vandelay",
                                       role="Analyst", status=handoff.READY_STATUS)]
        skipped = []
        items = handoff.build_work_order(queue, tracked, skipped=skipped)
        assert [q.company for q in skipped] == ["Hooli"]
        assert [(i.company, i.resume_from) for i in items] == [
            ("Vandelay", handoff.READY_STATUS), ("Acme", "")]
        out = tmp_path / "handoff"
        out.mkdir()
        handoff.write_tracker(out / handoff.DEFAULT_TRACKER_NAME, tracked)
        assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co) == 0
        assert "[handoff] evaluator Skip: 1 of 4 queued roles" in capsys.readouterr().out

    def test_a_lifted_skip_is_back_in_the_work_order(self, tmp_path):
        co = self._career_ops(tmp_path)
        apps = co / "data" / "applications.md"
        lifted = self.SKIP_ROW.replace("SKIP weak |", "SKIP weak — Set Evaluated 2026-06-02 (by hand) |")
        apps.write_text(apps.read_text(encoding="utf-8") + lifted, encoding="utf-8")
        queue = handoff.load_queue_from_tracker(co)
        assert [(r.company, r.skip_decided) for r in queue] == [("Acme", False), ("Hooli", False)]
        assert [i.company for i in handoff.build_work_order(queue, [])] == ["Hooli", "Acme"]

    def test_a_filled_form_on_a_skip_still_comes_back(self, tmp_path):
        """The Skip keeps a role out of the FRESH roles only. A form the agent
        filled — before a re-evaluation turned the role Skip, or because the
        person handed off a tagged card by hand — is waiting on the person's
        click, and the queue is what decides whether it is re-emitted."""
        co = self._career_ops(tmp_path)
        apps = co / "data" / "applications.md"
        apps.write_text(apps.read_text(encoding="utf-8") + self.SKIP_ROW, encoding="utf-8")
        ready = handoff.TrackedRole(key=handoff.role_key("Hooli", "Analyst"), company="Hooli",
                                    role="Analyst", status=handoff.READY_STATUS)
        items = handoff.build_work_order(handoff.load_queue_from_tracker(co), [ready])
        assert [(i.company, i.resume_from) for i in items] == [
            ("Hooli", handoff.READY_STATUS), ("Acme", "")]


class TestSharedTailorCaller:
    """Review bug: each pooled row resolved its own LLM caller, giving every
    worker a private Gemini rate limiter (free-tier pacing defeated). The
    adapter resolves once, lazily, and shares the caller across rows."""

    def test_caller_resolved_once_and_shared(self, monkeypatch, tmp_path):
        import pipeline.resume_tailor as rt
        from pipeline import resume_content
        resolved = []
        captured = []
        monkeypatch.setattr(rt, "_resolve_caller",
                            lambda p, m: resolved.append(1) or (lambda s, u: "{}"))
        monkeypatch.setattr(resume_content, "generate_for_job",
                            lambda co, job, caller=None, **kw: captured.append(caller) or None)
        fn = handoff._make_tailor_fn(tmp_path)
        item = handoff.WorkOrderItem(rank=1, num="1", score=4.5, company="A", role="R",
                                     board="linkedin", url="u")
        fn(item); fn(item)
        # Every row shares ONE caller object…
        assert captured[0] is captured[1]
        assert captured[0] is not None
        # …which resolves the provider lazily on first INVOCATION (a fully
        # cached run never invokes it, so a keyless machine still works)…
        assert resolved == []
        assert captured[0]("sys", "user") == "{}"
        assert captured[0]("sys", "user") == "{}"
        # …and exactly once across invocations (one shared rate limiter).
        assert resolved == [1]

    def test_a_caller_that_cannot_be_built_is_tried_once(self, monkeypatch, tmp_path):
        # Building one can start a process: an agent CLI's sign-in check (#299).
        import pipeline.resume_tailor as rt
        from pipeline import resume_content
        tries, captured = [], []

        def refuse(provider, model):
            tries.append(1)
            raise RuntimeError("Claude Code is not signed in.")
        monkeypatch.setattr(rt, "_resolve_caller", refuse)
        monkeypatch.setattr(resume_content, "generate_for_job",
                            lambda co, job, caller=None, **kw: captured.append(caller) or None)
        fn = handoff._make_tailor_fn(tmp_path)
        fn(handoff.WorkOrderItem(rank=1, num="1", score=4.5, company="A", role="R",
                                 board="linkedin", url="u"))
        for _ in range(3):
            with pytest.raises(RuntimeError, match="not signed in"):
                captured[0]("sys", "user")
        assert tries == [1]

    def test_builds_from_the_handoff_profile_dir(self, monkeypatch, tmp_path):
        # The tailor now builds from PROFILE.md in the handoff dir (resume_content),
        # not the slot-edit tailor — so _make_tailor_fn threads out_dir through.
        from pipeline import resume_content
        calls = {}
        monkeypatch.setattr(resume_content, "generate_for_job",
                            lambda co, job, **kw: calls.update(career_ops=co, **kw) or "Acme.pdf")
        handoff_dir = tmp_path / "handoff"
        fn = handoff._make_tailor_fn(tmp_path / "career-ops", handoff_dir)
        item = handoff.WorkOrderItem(rank=1, num="1", score=4.5, company="Acme", role="SWE",
                                     board="linkedin", url="u")
        assert fn(item) == "Acme.pdf"
        assert calls["profile_dir"] == handoff_dir
        assert calls["career_ops"] == tmp_path / "career-ops"


class TestOutDirEnv:
    """HANDOFF_OUT_DIR points the work-order at a directory the user's browser
    agent can actually reach (e.g. the folder a Cowork session is connected
    to). Resolved inside run()/default_out_dir() so the CLI, orchestrate, and
    the UI all honor it from one place; an explicit out_dir still wins."""

    TRACKER = (
        "# Applications Tracker\n\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 1 | 2026-07-01 | Acme | Engineer | 4.2/5 | Evaluated | X | [001](reports/001.md) | https://www.linkedin.com/jobs/view/1 — fit |\n"
    )

    def _career_ops(self, tmp_path):
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(self.TRACKER, encoding="utf-8")
        return co

    def test_env_dir_used_when_out_dir_omitted(self, tmp_path, monkeypatch):
        agent_home = tmp_path / "agent-home"
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(agent_home))
        rc = handoff.run(queue_path=tmp_path / "missing.jsonl",
                         career_ops=self._career_ops(tmp_path))
        assert rc == 0
        assert handoff.work_order_paths(agent_home, "linkedin")[0].exists()  # Acme → LinkedIn
        assert (agent_home / handoff.DEFAULT_TRACKER_NAME).exists()

    def test_explicit_out_dir_beats_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(tmp_path / "env-dir"))
        explicit = tmp_path / "explicit"
        rc = handoff.run(queue_path=tmp_path / "missing.jsonl",
                         career_ops=self._career_ops(tmp_path),
                         out_dir=explicit)
        assert rc == 0
        assert handoff.work_order_paths(explicit, "linkedin")[0].exists()  # Acme → LinkedIn
        assert not (tmp_path / "env-dir").exists()

    def test_default_out_dir_helper_exposed(self, tmp_path, monkeypatch):
        # The UI reads results/prompt paths from the same resolver run() uses.
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(tmp_path / "agent-home"))
        assert handoff.default_out_dir() == tmp_path / "agent-home"
        monkeypatch.delenv("HANDOFF_OUT_DIR")
        assert handoff.default_out_dir() == handoff.ROOT / "output" / "handoff"


class TestTrackerStatusSync:
    """Bridge: agent writeback surfaces in career-ops' applications.md — the
    tracker the UI renders and the cloud maintains. applied->Applied, skip->SKIP;
    handoff/claimed stay dedup-only. Anchored by company/role identity (cloud
    row-numbers are minted independently), reusing the UI's record_status_changes
    so a pending cloud override is queued for the edit-tracker push. The autouse
    conftest fixture isolates the override file to tmp."""

    APPS = (
        "# Applications Tracker\n\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 7 | 2026-07-01 | Acme | AI Engineer | 4.5/5 | Evaluated | X | [007](reports/007.md) | https://www.linkedin.com/jobs/view/7 |\n"
        "| 8 | 2026-07-01 | Globex | Backend Engineer | 4.2/5 | Evaluated | X | [008](reports/008.md) | https://www.indeed.com/viewjob?jk=8 |\n"
    )

    def _apps(self, tmp_path, text=None):
        p = tmp_path / "applications.md"
        p.write_text(text or self.APPS, encoding="utf-8")
        return p

    def _wb(self, company, role, status):
        return handoff.TrackedRole(key=handoff.role_key(company, role),
                                   company=company, role=role, status=status)

    def _status(self, apps_md, company, role):
        want = handoff.role_key(company, role)
        for row in app_data.parse_applications(apps_md):
            if handoff.role_key(row["company"], row["role"]) == want:
                return row.get("status_canonical")
        return None

    def _apps_status(self, tmp_path, status):
        # The APPS fixture with Acme's row set to `status`.
        return self._apps(tmp_path, self.APPS.replace(
            "| Acme | AI Engineer | 4.5/5 | Evaluated",
            f"| Acme | AI Engineer | 4.5/5 | {status}"))

    def test_two_rows_of_one_role_take_the_outcome_by_posting(self, tmp_path):
        """Two openings with one title at one company share a role_key; the
        agent's outcome is for the posting it worked, which is not always the
        row the tracker lists last."""
        apps = self._apps(tmp_path, self.APPS.replace(
            "| 8 | 2026-07-01 | Globex | Backend Engineer",
            "| 8 | 2026-07-01 | Acme | AI Engineer"))
        wb = self._wb("Acme", "AI Engineer", "applied")
        wb.url = "https://www.linkedin.com/jobs/view/7"
        assert handoff.sync_tracker_statuses([wb], apps) == 1
        assert {r["num"]: r["status"] for r in app_data.parse_applications(apps)} == \
            {"7": "Applied", "8": "Evaluated"}

    def test_with_no_posting_to_go_by_the_one_row_still_open_takes_it(self, tmp_path, capsys):
        """An outcome is only ever written onto an Evaluated row, so where the
        posting does not decide, the one such row left does; with none left
        there is nothing to say."""
        text = self.APPS.replace(
            "| 8 | 2026-07-01 | Globex | Backend Engineer | 4.2/5 | Evaluated",
            "| 8 | 2026-07-01 | Acme | AI Engineer - Remote | 4.2/5 | Discarded")
        apps = self._apps(tmp_path, text)
        wb = self._wb("Acme", "AI Engineer", "applied")
        assert handoff.sync_tracker_statuses([wb], apps) == 1
        assert [r["status"] for r in app_data.parse_applications(apps)] == ["Applied", "Discarded"]
        assert handoff.sync_tracker_statuses([wb], apps) == 0
        assert "not marked" not in capsys.readouterr().out

    def test_a_row_already_carrying_the_outcome_may_be_its_own(self, tmp_path, capsys):
        """Two rows, nothing to tell them apart, one already Applied: that one
        may be the outcome's, set by the person after being told, so a second
        read of the same writeback marks nothing."""
        text = self.APPS.replace(
            "| 7 | 2026-07-01 | Acme | AI Engineer | 4.5/5 | Evaluated",
            "| 7 | 2026-07-01 | Acme | AI Engineer | 4.5/5 | Applied").replace(
            "| 8 | 2026-07-01 | Globex | Backend Engineer", "| 8 | 2026-07-01 | Acme | AI Engineer")
        apps = self._apps(tmp_path, text)
        assert handoff.sync_tracker_statuses([self._wb("Acme", "AI Engineer", "applied")], apps) == 0
        assert [r["status"] for r in app_data.parse_applications(apps)] == ["Applied", "Evaluated"]
        assert "not marked" not in capsys.readouterr().out

    def test_rows_that_cannot_be_told_apart_are_named(self, tmp_path, capsys):
        apps = self._apps(tmp_path, self.APPS.replace(
            "| 8 | 2026-07-01 | Globex | Backend Engineer", "| 8 | 2026-07-01 | Acme | AI Engineer"))
        assert handoff.sync_tracker_statuses([self._wb("Acme", "AI Engineer", "applied")], apps) == 0
        printed = capsys.readouterr().out
        assert "1 outcome(s) not marked" in printed
        assert "Acme - AI Engineer (applied, no posting written back): rows 7, 8" in printed

    def test_of_two_rows_of_one_posting_the_open_one_takes_it(self, tmp_path):
        """One posting twice (the daily's row and an Add-Job's): the outcome
        goes to the copy still Evaluated, whichever comes last."""
        apps = self._apps(tmp_path, self.APPS.replace(
            "| 8 | 2026-07-01 | Globex | Backend Engineer | 4.2/5 | Evaluated | X | "
            "[008](reports/008.md) | https://www.indeed.com/viewjob?jk=8 |",
            "| 8 | 2026-07-01 | Acme | AI Engineer | 4.2/5 | Discarded | X | "
            "[008](reports/008.md) | https://www.linkedin.com/jobs/view/7 |"))
        wb = self._wb("Acme", "AI Engineer", "applied")
        wb.url = "https://www.linkedin.com/jobs/view/7"
        assert handoff.sync_tracker_statuses([wb], apps) == 1
        assert [r["status"] for r in app_data.parse_applications(apps)] == ["Applied", "Discarded"]

    def test_a_posting_only_an_older_evaluation_named_still_finds_its_row(self, tmp_path):
        """The writeback's posting can be one a row's Notes hold from before
        its re-evaluation: that row, as the board's locator finds it."""
        notes = ("https://www.linkedin.com/jobs/view/88 — Re-eval 2026-07-02 (4.0→4.2): "
                 "https://www.linkedin.com/jobs/view/89")
        assert app_data.extract_url(notes).endswith("/89")
        apps = self._apps(tmp_path, self.APPS.replace(
            "[007](reports/007.md) | https://www.linkedin.com/jobs/view/7 |",
            f"[007](reports/007.md) | {notes} |").replace(
            "| 8 | 2026-07-01 | Globex | Backend Engineer | 4.2/5 | Evaluated | X | "
            "[008](reports/008.md) | https://www.indeed.com/viewjob?jk=8 |",
            "| 8 | 2026-07-01 | Acme | AI Engineer | 4.2/5 | Evaluated | X | "
            "[008](reports/008.md) | https://www.linkedin.com/jobs/view/7 |"))
        wb = self._wb("Acme", "AI Engineer", "applied")
        wb.url = "https://www.linkedin.com/jobs/view/88"
        assert handoff.sync_tracker_statuses([wb], apps) == 1
        assert [r["status"] for r in app_data.parse_applications(apps)] == ["Applied", "Evaluated"]

    def test_applied_marks_applied_and_queues_cloud_override(self, tmp_path):
        apps = self._apps(tmp_path)
        n = handoff.sync_tracker_statuses([self._wb("Acme", "AI Engineer", "applied")], apps)
        assert n == 1
        assert self._status(apps, "Acme", "AI Engineer") == "Applied"
        # A pending, identity-anchored cloud override is queued for edit-tracker.
        vals = [v for v in app_data.load_status_overrides().values()
                if app_data.override_identity(v) == ("Acme", "AI Engineer")]
        assert vals and app_data.override_status(vals[0]) == "Applied"

    def test_skip_marks_skip(self, tmp_path):
        apps = self._apps(tmp_path)
        handoff.sync_tracker_statuses([self._wb("Globex", "Backend Engineer", "skipped")], apps)
        assert self._status(apps, "Globex", "Backend Engineer") == "SKIP"

    def test_handoff_and_claimed_not_synced(self, tmp_path):
        apps = self._apps(tmp_path)
        n = handoff.sync_tracker_statuses(
            [self._wb("Acme", "AI Engineer", "handoff"),
             self._wb("Globex", "Backend Engineer", "claimed")], apps)
        assert n == 0
        assert self._status(apps, "Acme", "AI Engineer") == "Evaluated"
        assert self._status(apps, "Globex", "Backend Engineer") == "Evaluated"

    def test_already_applied_row_is_idempotent(self, tmp_path):
        # A row already reflected (not Evaluated) is left untouched — no re-write,
        # no re-queued cloud override.
        apps = self._apps_status(tmp_path, "Applied")
        assert handoff.sync_tracker_statuses([self._wb("Acme", "AI Engineer", "applied")], apps) == 0
        assert app_data.load_status_overrides() == {}

    def test_does_not_downgrade_a_further_along_status(self, tmp_path):
        # M1: a stale `applied` writeback must not revert a manually-advanced row.
        apps = self._apps_status(tmp_path, "Responded")
        assert handoff.sync_tracker_statuses([self._wb("Acme", "AI Engineer", "applied")], apps) == 0
        assert self._status(apps, "Acme", "AI Engineer") == "Responded"

    def test_skip_does_not_clobber_applied(self, tmp_path):
        # M1: `skip:already-applied` on an already-Applied row must not downgrade it.
        apps = self._apps_status(tmp_path, "Applied")
        assert handoff.sync_tracker_statuses([self._wb("Acme", "AI Engineer", "skipped")], apps) == 0
        assert self._status(apps, "Acme", "AI Engineer") == "Applied"

    def test_resolves_across_legal_suffix_and_decoration_variance(self, tmp_path):
        # M2: the writeback identity differs from the tracker's by a legal suffix
        # AND a "- Remote" decoration, but role_key normalizes both, so the row
        # still resolves (and the override anchors on the tracker's clean identity).
        apps = self._apps(tmp_path,
            "# Applications Tracker\n\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 4 | 2026-07-01 | Ryan | Backend Engineer | 4.3/5 | Evaluated | X | [004](reports/004.md) | https://www.indeed.com/viewjob?jk=4 |\n")
        n = handoff.sync_tracker_statuses(
            [self._wb("Ryan, LLC", "Backend Engineer - Remote", "applied")], apps)
        assert n == 1
        assert self._status(apps, "Ryan", "Backend Engineer") == "Applied"
        vals = list(app_data.load_status_overrides().values())
        assert vals and app_data.override_identity(vals[0]) == ("Ryan", "Backend Engineer")

    def test_queued_override_reanchors_on_a_renumbered_tracker(self, tmp_path):
        # The point of identity anchoring: the queued override carries
        # company/role, so a push re-resolves it onto the correct row even when
        # the cloud tracker numbers that role differently (8 locally -> 42 cloud;
        # the Push's pull merges the cloud's rows in under the cloud's numbers).
        apps = self._apps(tmp_path)
        handoff.sync_tracker_statuses([self._wb("Globex", "Backend Engineer", "applied")], apps)
        cloud = self.APPS.replace("| 8 |", "| 42 |")
        plan = app_data.plan_push(cloud, cloud, app_data.load_status_overrides())
        assert not plan["unresolved"] and not plan["local"]
        assert plan["payload"]["42"]["status"] == "Applied"      # re-anchored onto the cloud's num

    def test_role_absent_from_tracker_is_skipped(self, tmp_path):
        apps = self._apps(tmp_path)
        assert handoff.sync_tracker_statuses(
            [self._wb("Nowhere", "Ghost Engineer", "applied")], apps) == 0

    def test_missing_applications_md_is_noop(self, tmp_path):
        assert handoff.sync_tracker_statuses(
            [self._wb("Acme", "AI Engineer", "applied")], tmp_path / "nope.md") == 0


class TestSeveralOpeningsOfOneTitle:
    """Three openings of one employer share a role_key, so one is offered at a
    time. The others are named, never offered, and each outcome the agent
    writes back reaches its own row."""

    HEADER = ("| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
              "|---|------|---------|------|-------|--------|-----|--------|-------|\n")

    @staticmethod
    def _url(n):
        return f"https://www.linkedin.com/jobs/view/41000000{n}/"

    def _setup(self, tmp_path, scores):
        co, out = tmp_path / "co", tmp_path / "handoff"
        (co / "data").mkdir(parents=True)
        out.mkdir()
        (co / "data" / "applications.md").write_text(self.HEADER + "".join(
            f"| {n} | 2026-12-01 | Birch Health | Patient Access Representative | {score}/5 "
            f"| Evaluated | X | [{n}](reports/{n}.md) | req 700{n} — {self._url(n)} — ok |\n"
            for n, score in scores.items()), encoding="utf-8")
        return co, out

    def _build(self, co, out):
        assert handoff.run(queue_path=co / "none.jsonl", out_dir=out, career_ops=co) == 0
        return [(r["url"], r["status"]) for r in self._rows(out)]

    @staticmethod
    def _rows(out):
        path = handoff.work_order_paths(out, "linkedin")[0]
        return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]

    def _write_back(self, out, statuses):
        """The agent's work-order file: a line per {opening: status}."""
        handoff.work_order_paths(out, "linkedin")[0].write_text("".join(json.dumps({
            "company": "Birch Health", "role": "Patient Access Representative",
            "url": self._url(n), "status": status}) + "\n" for n, status in statuses.items()),
            encoding="utf-8")

    def _board(self, co):
        return {r["num"]: r["status_canonical"] for r in app_data.parse_applications(
            co / "data" / "applications.md")}

    def test_one_is_offered_and_the_others_are_named(self, tmp_path, capsys):
        co, out = self._setup(tmp_path, {1: 4.1, 2: 4.6, 3: 4.3})
        # The best of them, not the first the tracker lists.
        assert self._build(co, out) == [(self._url(2), "")]
        said = capsys.readouterr().out
        assert "[handoff] not offered: 2 role(s) with the same company and title" in said
        for n in (1, 3):
            assert f"(row {n}, " in said and self._url(n) in said
        assert self._url(2) not in said
        # Applied to: the others stay out of the work-order, and are named still.
        self._write_back(out, {2: "applied"})
        assert self._build(co, out) == []
        said = capsys.readouterr().out
        assert "not offered: 2 role(s)" in said and self._url(2) not in said
        assert self._board(co) == {"1": "Evaluated", "2": "Applied", "3": "Evaluated"}

    def test_a_filled_form_stays_with_its_own_opening(self, tmp_path):
        """A better-scored opening evaluated since must not take the pre-fill:
        nobody filled its form."""
        co, out = self._setup(tmp_path, {2: 4.6, 1: 4.1})
        self._write_back(out, {1: handoff.READY_STATUS})
        for _ in range(2):
            assert self._build(co, out) == [(self._url(1), handoff.READY_STATUS)]

    def test_every_filled_form_comes_back(self, tmp_path):
        """The log sends the person to the other openings' cards, so several
        forms can wait at once, where the ledger holds one status for them."""
        co, out = self._setup(tmp_path, {1: 4.6, 2: 4.4, 3: 4.2})
        forms = {n: (self._url(n), handoff.READY_STATUS) for n in (1, 2)}
        self._write_back(out, dict.fromkeys(forms, handoff.READY_STATUS))
        for _ in range(2):
            assert self._build(co, out) == [forms[1], forms[2]]
        # One is sent, written under its pre-fill rather than over it.
        rows = self._rows(out)
        handoff.work_order_paths(out, "linkedin")[0].write_text("".join(
            json.dumps(r) + "\n" for r in [*rows, {**rows[1], "status": "applied"}]), encoding="utf-8")
        for _ in range(2):
            assert self._build(co, out) == [forms[1]]
        assert self._board(co) == {"1": "Evaluated", "2": "Applied", "3": "Evaluated"}

    def test_a_sent_form_is_not_another_openings(self, tmp_path, capsys):
        """The person clicks Submit and marks the card, which the ledger never
        hears of: the title's other openings must not come back as the form."""
        co, out = self._setup(tmp_path, {1: 4.6, 2: 4.4, 3: 4.5})
        self._write_back(out, {1: handoff.READY_STATUS})
        self._build(co, out)
        app_data.record_status_changes(co / "data" / "applications.md", [
            ("1", "Applied", "Birch Health", "Patient Access Representative")])
        capsys.readouterr()
        assert self._build(co, out) == []
        assert "not offered: 2 role(s)" in capsys.readouterr().out
        # Handed off from its own card, the next one's form does.
        self._write_back(out, {2: handoff.READY_STATUS})
        for _ in range(2):
            assert self._build(co, out) == [(self._url(2), handoff.READY_STATUS)]

    def test_a_form_follows_its_role_to_a_new_posting(self, tmp_path):
        """No card is left for the posting it was filled for: that is the row's
        own re-evaluation on a re-post, not a form that was sent."""
        co, out = self._setup(tmp_path, {1: 4.6})
        self._write_back(out, {1: handoff.READY_STATUS})
        self._build(co, out)
        apps = co / "data" / "applications.md"
        apps.write_text(apps.read_text(encoding="utf-8").replace(self._url(1), self._url(9)),
                        encoding="utf-8")
        assert self._build(co, out) == [(self._url(9), handoff.READY_STATUS)]

    @pytest.mark.parametrize("source, waiting", [("writeback", True), ("applied_table", False)])
    def test_whose_status_the_ledger_holds(self, source, waiting):
        """Another opening's outcome leaves this form waiting only when the agent
        wrote it, and so knew the posting."""
        said, form = (_tracked("Birch Health", "Patient Access Representative", status, self._url(n))
                      for n, status in ((2, "applied"), (1, handoff.READY_STATUS)))
        said.source = source
        assert handoff.waiting_forms([said], [form]) == ({handoff._opening(form)} if waiting else set())
        moved = replace(form, status="skipped")
        assert handoff.waiting_forms([said], [form, moved]) == set()

    def test_a_job_log_line_settles_a_filled_form(self, tmp_path):
        """It names no posting, so it may be this one: offered again, the form
        would be a second application."""
        co, out = self._setup(tmp_path, {1: 4.6, 2: 4.4})
        self._write_back(out, {1: handoff.READY_STATUS})
        self._build(co, out)
        log = tmp_path / "JOB_LOG.md"
        log.write_text("## Applied\n| Date | Company | Role | Location | Board | Method |\n"
                       "|---|---|---|---|---|---|\n| 2026-12-20 | Birch Health "
                       "| Patient Access Representative | Dallas | LinkedIn | Easy Apply |\n",
                       encoding="utf-8")
        assert handoff.run(queue_path=co / "none.jsonl", out_dir=out, career_ops=co, job_log=log) == 0
        assert self._rows(out) == []

    def test_a_status_the_ledger_has_no_room_for_is_said(self, tmp_path, capsys):
        co, out = self._setup(tmp_path, {1: 4.6, 2: 4.4})
        self._write_back(out, {1: "applied", 2: "handoff"})
        assert self._build(co, out) == []
        assert f"(row 2, 4.4/5, written back as handoff): {self._url(2)}" in capsys.readouterr().out

    def test_the_per_role_prompt_finds_its_row_by_posting(self):
        """The work-order may list another opening under the same title, whose
        row an agent told to look for the role would write the outcome on."""
        prompt = handoff.role_prompt("Birch Health", "Patient Access Representative", self._url(2))
        assert "If no row there has this posting's URL, append a JSON line: " in prompt

    @pytest.mark.parametrize("first, second, board", [
        ("applied", "applied", ["Applied", "Applied"]),
        ("applied", "skip: too far", ["Applied", "SKIP"]),
        ("handoff", "skip: closed", ["Evaluated", "SKIP"]),
    ])
    def test_every_opening_gets_its_own_outcome(self, tmp_path, capsys, first, second, board):
        """The ledger keeps one status for the key, and the build rewrites the
        file, so an outcome that missed its row here was gone."""
        co, out = self._setup(tmp_path, {1: 4.6, 2: 4.4})
        self._write_back(out, {1: first, 2: second})
        self._build(co, out)
        assert list(self._board(co).values()) == board
        assert "not offered" not in capsys.readouterr().out      # both were just worked

    def test_an_outcome_whose_posting_has_no_row_marks_no_other(self, tmp_path):
        co, out = self._setup(tmp_path, {1: 4.6, 2: 4.4})
        self._write_back(out, {1: "applied", 9: "applied"})
        self._build(co, out)
        assert self._board(co) == {"1": "Applied", "2": "Evaluated"}

    def test_two_copies_of_one_role_still_take_one_outcome(self, tmp_path):
        """Only an outcome whose posting is another row's own is added: with one
        row for the title, the stronger status stands for it as before."""
        apps = tmp_path / "applications.md"
        co, _ = self._setup(tmp_path, {1: 4.6})
        apps.write_text((co / "data" / "applications.md").read_text(encoding="utf-8"),
                        encoding="utf-8")
        blocked, skipped = (_tracked("Birch Health", "Patient Access Representative", status, url)
                            for status, url in (("handoff", "https://www.indeed.com/viewjob?jk=1"),
                                                ("skipped", self._url(1))))
        assert handoff.sync_tracker_statuses([blocked], apps, every=[blocked, skipped]) == 0


class TestRolesWithNoLatinName:
    """A company or role with no ASCII letter or digit used to key as "" in
    role_key, so every fully non-Latin role was "::": the work-order emitted
    the first and hid the rest, and an outcome for one was written onto
    whichever such row came last in the tracker — which the board now places
    and Push sends. Each half now keys in its own script (identity_key)."""

    JP = ("株式会社テスト", "データアナリスト", "https://www.linkedin.com/jobs/view/101")
    RU = ("Яндекс", "Аналитик", "https://www.linkedin.com/jobs/view/102")
    APPS = (
        "# Applications Tracker\n\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 1 | 2026-12-01 | 株式会社テスト | データアナリスト | 4.6/5 | Evaluated | X | "
        "[001](reports/001.md) | https://www.linkedin.com/jobs/view/101 |\n"
        "| 2 | 2026-12-01 | Яндекс | Аналитик | 4.0/5 | Evaluated | X | "
        "[002](reports/002.md) | https://www.linkedin.com/jobs/view/102 |\n"
    )

    def _queue(self):
        return [handoff.QueueRole(num="1", score=4.6, company=self.JP[0], role=self.JP[1],
                                  url=self.JP[2], status="Evaluated"),
                handoff.QueueRole(num="2", score=4.0, company=self.RU[0], role=self.RU[1],
                                  url=self.RU[2], status="Evaluated")]

    def test_each_half_keys_in_its_own_script(self):
        jp, ru = handoff.role_key(*self.JP[:2]), handoff.role_key(*self.RU[:2])
        assert jp != ru and handoff._names_a_role(jp) and handoff._names_a_role(ru)
        assert handoff.role_key("ЯНДЕКС", "АНАЛИТИК") == ru                   # case-folded
        # Half non-Latin: the Latin half alone no longer stands for the role.
        assert handoff.role_key("Google", "データアナリスト") != handoff.role_key("Google", "Аналитик")
        assert handoff.role_key("株式会社テスト", "Data Analyst") != \
            handoff.role_key("Яндекс", "Data Analyst")
        # A Latin name keys exactly as before.
        assert handoff.role_key("Ryan, LLC", "SWE - Remote") == "ryan::swe"
        assert handoff.role_key("Яндекс LLC", "Аналитик") == ru               # suffix still peeled

    def test_both_roles_are_offered_and_one_applied_hides_only_itself(self):
        items = handoff.build_work_order(self._queue(), [])
        assert [i.company for i in items] == [self.JP[0], self.RU[0]]
        tracker = [_tracked(self.JP[0], self.JP[1], "applied", self.JP[2])]
        assert [i.company for i in handoff.build_work_order(self._queue(), tracker)] == [self.RU[0]]

    def test_a_writeback_moves_its_own_row_and_no_other(self, tmp_path):
        apps = tmp_path / "applications.md"
        apps.write_text(self.APPS, encoding="utf-8")
        out = tmp_path / "handoff"
        out.mkdir()
        handoff.work_order_paths(out, "linkedin")[0].write_text(json.dumps(
            {"company": self.JP[0], "role": self.JP[1], "url": self.JP[2], "status": "applied"},
            ensure_ascii=False) + "\n", encoding="utf-8")
        late = handoff.load_all_writeback(out)
        assert handoff.sync_tracker_statuses(late, apps) == 1
        status = {r["num"]: r["status"] for r in app_data.parse_applications(apps)}
        assert status == {"1": "Applied", "2": "Evaluated"}
        overrides = app_data.load_status_overrides()
        assert [app_data.override_identity(v) for v in overrides.values()] == [self.JP[:2]]
        plan = app_data.plan_push(self.APPS, self.APPS, overrides)
        assert nameless(plan["payload"]) == {"1": "Applied"} and not plan["unresolved"]

    def test_a_name_with_non_latin_letters_keys_in_full(self):
        """Not only a name with no ASCII at all: one holding any letter from
        outside the Latin alphabet is keyed in full, since its ASCII residue
        is shared by unrelated names — a group prefix, a language name in a
        title, a salary range's digits."""
        rk = handoff.role_key
        assert rk("SK하이닉스", "Data Analyst") != rk("SK텔레콤", "Data Analyst")
        assert rk("NTTデータ", "エンジニア") != rk("NTTドコモ", "エンジニア")
        assert rk("Google", "Java开发工程师") != rk("Google", "Java架构师")
        assert rk("株式会社テスト", "データアナリスト（年収600万円～900万円）") != \
            rk("株式会社テスト", "インフラエンジニア（年収600万円～900万円）")
        # Latin script keys as it always has, accents and all, and a fullwidth
        # Latin name as the Latin it displays.
        assert rk("Nestlé, Inc.", "Engineer - Remote") == "nestl::engineer"
        assert rk("Hawaiʻi Pacific Health", "RN") == "hawaiipacifichealth::rn"
        assert rk("ＮＴＴ", "SE") == rk("NTT", "SE") == "ntt::se"
        assert rk("ＮＴＴデータ", "SE") == rk("NTTデータ", "SE")

    def test_a_qualifier_conflicts_only_within_its_script(self):
        """One posting's copies on two boards can carry its qualifier in two
        languages; two offices are two qualifiers in one."""
        def offered(applied_role, queued_role):
            queue = [handoff.QueueRole(num="1", score=4.0, company="Sony", role=queued_role,
                                       url="https://www.indeed.com/viewjob?jk=1", status="Evaluated")]
            return bool(handoff.build_work_order(queue, [_tracked("Sony", applied_role, "applied")]))
        assert not offered("Backend Engineer (Remote)", "Backend Engineer (リモート)")
        assert not offered("Software Engineer (東京)", "Software Engineer (Tokyo)")
        assert offered("Software Engineer (東京)", "Software Engineer (大阪)")
        assert offered("Software Engineer (Tokyo)", "Software Engineer (Osaka)")
        # A fullwidth bracket is a bracket: the qualifier is optional, the req id noise.
        assert not offered("データアナリスト", "データアナリスト（リモート）")
        assert handoff.role_key("テスト", "データアナリスト［R12345］") == \
            handoff.role_key("テスト", "データアナリスト")

    def test_a_compatibility_character_counts_as_what_it_shows(self):
        rk = handoff.role_key
        assert rk("Acme", "Software Engineer Ⅱ") != rk("Acme", "Software Engineer Ⅲ")
        assert rk("Acme", "Software Engineer Ⅱ") == rk("Acme", "Software Engineer II")
        assert rk("ＩＢＭ Japan", "SE") != rk("ＮＥＣ Japan", "SE")

    def test_a_job_log_entry_hides_only_its_own_title(self):
        """A JOB_LOG skip for "腾讯 — Java架构师" keyed as "::java", the key
        of every Java title at every such employer, and parse_job_log dropped
        it; now it is recorded for that title, and hides no other."""
        queue = [handoff.QueueRole(num="1", score=4.8, company="腾讯", role="Java架构师",
                                   url="https://www.linkedin.com/jobs/view/111", status="Evaluated"),
                 handoff.QueueRole(num="2", score=4.0, company="腾讯", role="Java开发工程师",
                                   url="https://www.linkedin.com/jobs/view/112", status="Evaluated")]
        log = "### Skipped this run\n- **腾讯 — Java架构师** (LinkedIn): 外包.\n"
        tracked = handoff.reconcile(log, [], known_companies={handoff.norm_company("腾讯")})
        assert [t.key for t in tracked] == [handoff.role_key("腾讯", "Java架构师")]
        assert [i.role for i in handoff.build_work_order(queue, tracked)] == ["Java开发工程师"]

    def test_an_outcome_for_a_role_with_no_name_is_still_recorded(self, tmp_path):
        """A company of "—" has no letter in any script, but the work-order
        offers its role like any other, so what the agent did is recorded: not
        read, the role came back on the next build and was applied to again.
        Which tracker row it is, the posting decides (sync_tracker_statuses)."""
        url = "https://www.linkedin.com/jobs/view/103"
        queue = [handoff.QueueRole(num="3", score=4.2, company="—", role="Data Analyst",
                                   url=url, status="Evaluated")]
        assert [i.role for i in handoff.build_work_order(queue, [])] == ["Data Analyst"]
        wo = handoff.work_order_paths(tmp_path, "linkedin")[0]
        wo.write_text(json.dumps({"company": "—", "role": "Data Analyst", "url": url,
                                  "status": "applied"}, ensure_ascii=False) + "\n",
                      encoding="utf-8")
        back = handoff.load_writeback(wo)
        assert [t.key for t in back] == ["::dataanalyst"]
        assert handoff.build_work_order(queue, back) == []

    def test_an_outcome_goes_to_the_row_of_its_posting(self, tmp_path, capsys):
        """Two rows one key cannot tell apart: the outcome lands on the row
        whose posting the agent wrote back, never on the last such row, and
        with no posting to go by it lands on neither and is named."""
        apps = tmp_path / "applications.md"
        text = (
            "# Applications Tracker\n\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 1 | 2026-12-01 | — | Data Analyst | 4.6/5 | Evaluated | X | "
            "[001](reports/001.md) | https://www.linkedin.com/jobs/view/201 |\n"
            "| 2 | 2026-12-01 | ? | Data Analyst | 4.0/5 | Evaluated | X | "
            "[002](reports/002.md) | https://www.linkedin.com/jobs/view/202 |\n")
        apps.write_text(text, encoding="utf-8")
        first = handoff.TrackedRole(key=handoff.role_key("—", "Data Analyst"), company="—",
                                    role="Data Analyst", status="applied",
                                    url="https://www.linkedin.com/jobs/view/201?trk=x")
        assert handoff.sync_tracker_statuses([first], apps) == 1
        assert {r["num"]: r["status"] for r in app_data.parse_applications(apps)} == \
            {"1": "Applied", "2": "Evaluated"}

        apps.write_text(text, encoding="utf-8")
        first.url = ""
        assert handoff.sync_tracker_statuses([first], apps) == 0
        assert {r["status"] for r in app_data.parse_applications(apps)} == {"Evaluated"}
        assert "1 outcome(s) not marked" in capsys.readouterr().out

    def test_a_ledger_entry_keyed_before_this_is_rekeyed_from_its_role(self, tmp_path):
        """An entry the old key wrote as "::" hid every fully non-Latin role.
        Re-keyed from the company and role it stored — the role the agent acted
        on — it keeps that one handled and gives the others back."""
        ledger = tmp_path / "role-status.jsonl"
        ledger.write_text("\n".join(json.dumps(o, ensure_ascii=False) for o in (
            {"key": "::", "company": self.JP[0], "role": self.JP[1], "status": "applied",
             "source": "writeback"},
            {"key": "acme::swe", "company": "Acme", "role": "SWE", "status": "skipped"},
            {"key": "::", "company": "", "role": "", "status": "handoff"},
        )) + "\n", encoding="utf-8")
        loaded = handoff.load_tracker(ledger)
        assert [t.key for t in loaded] == [handoff.role_key(*self.JP[:2]), "acme::swe", "::"]
        assert [i.company for i in handoff.build_work_order(self._queue(), loaded)] == [self.RU[0]]
        # A re-keyed entry folds into one already under its key.
        merged = handoff.reconcile("", loaded, writeback=[
            _tracked(self.JP[0], self.JP[1], "claimed")])
        assert sum(t.key == handoff.role_key(*self.JP[:2]) for t in merged) == 1

    def test_the_per_role_prompt_writes_the_names_as_they_are(self):
        """The fallback line the agent appends is read back either way, but a
        person copies it, and "\\u682a\\u5f0f…" names no role they can see."""
        prompt = handoff.role_prompt(self.JP[0], self.JP[1], self.JP[2])
        assert f'"company": "{self.JP[0]}", "role": "{self.JP[1]}"' in prompt

    def test_a_name_holding_a_line_separator_reads_back(self, tmp_path):
        """The writers put names in raw, and U+2028 is a line break only to
        str.splitlines: a jsonl line is split at "\\n" alone."""
        wo = handoff.work_order_paths(tmp_path, "linkedin")[0]
        wo.write_text(json.dumps({"company": "Acme\u2028Labs", "role": "SWE", "url": "",
                                  "status": "applied"}, ensure_ascii=False) + "\n",
                      encoding="utf-8")
        assert [t.company for t in handoff.load_writeback(wo)] == ["Acme\u2028Labs"]

    def test_an_older_ledger_entry_is_rekeyed_once(self, tmp_path):
        """"Google / Java开发工程师" was "google::java", the key of every Java
        title there. Re-keyed from what it stored, it hides only its own role,
        and write_tracker stamps the rule, so the next read moves nothing."""
        ledger = tmp_path / "role-status.jsonl"
        ledger.write_text("\n".join(json.dumps(o, ensure_ascii=False) for o in (
            {"key": "google::java", "company": "Google", "role": "Java开发工程师",
             "status": "applied", "source": "writeback"},
            {"key": "acme::swe", "company": "Acme", "role": "SWE", "status": "skipped"},
        )) + "\n", encoding="utf-8")
        before = {}
        loaded = handoff.load_tracker(ledger, before=before)
        mine = handoff.role_key("Google", "Java开发工程师")
        assert [t.key for t in loaded] == [mine, "acme::swe"]
        assert set(before) == {"google::java", "acme::swe"}
        # Stored names that no longer name a role keep the key they came with.
        kept = tmp_path / "kept.jsonl"
        kept.write_text(json.dumps({"key": "acme::analyst", "company": "Acme", "role": "—",
                                    "status": "skipped"}, ensure_ascii=False) + "\n",
                        encoding="utf-8")
        assert [t.key for t in handoff.load_tracker(kept)] == ["acme::analyst"]
        queue = [handoff.QueueRole(num=str(n), score=4.0, company="Google", role=role,
                                   url=f"https://www.linkedin.com/jobs/view/30{n}",
                                   status="Evaluated")
                 for n, role in ((1, "Java开发工程师"), (2, "Java架构师"))]
        assert [i.role for i in handoff.build_work_order(queue, loaded)] == ["Java架构师"]
        handoff.write_tracker(ledger, loaded)
        assert all(json.loads(line)["keyed"] == handoff.IDENTITY_RULE
                   for line in ledger.read_text(encoding="utf-8").splitlines())
        again = {}
        assert {t.key for t in handoff.load_tracker(ledger, before=again)} == {mine, "acme::swe"}
        assert again == {}

    def _upgrade(self, tmp_path, rows, ledger, work_order=()):
        """A folder as a version before IDENTITY_RULE 2 left it."""
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(
            self.APPS.split("|---|")[0] + "|---|------|---------|------|-------|--------|-----|"
            "--------|-------|\n" + "".join(
                f"| {n} | 2026-12-01 | {c} | {r} | {sc}/5 | {st} | X | [00{n}](reports/00{n}.md) "
                f"| https://www.linkedin.com/jobs/view/10{n} |\n"
                for n, c, r, sc, st in rows), encoding="utf-8")
        out = tmp_path / "handoff"
        out.mkdir()
        (out / handoff.DEFAULT_TRACKER_NAME).write_text(
            "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in ledger), encoding="utf-8")
        if work_order:
            handoff.work_order_paths(out, "linkedin")[0].write_text(
                "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in work_order),
                encoding="utf-8")
        return co, out

    def _offered(self, out):
        path = handoff.work_order_paths(out, "linkedin")[0]
        if not path.exists():
            return []
        return [(o["company"], o["status"]) for o in map(json.loads, filter(
            None, path.read_text(encoding="utf-8").splitlines()))]

    SC = ("サイボウズ", "エンジニア")

    def test_roles_that_shared_an_old_key_are_named_once(self, tmp_path, capsys):
        """As a version before this left it: the agent applied to the Japanese
        role, the outcome landed on the Russian row, and one "::" entry hid all
        three. Nothing on disk says which status is whose, so the run marks
        nothing, offers the role nothing is recorded for — the old work-order
        offered only one role per key, so the agent never saw it — and names
        every role with what is recorded and what applications.md says, once."""
        co, out = self._upgrade(tmp_path, [
            (1, *self.JP[:2], 4.6, "Evaluated"), (2, *self.RU[:2], 4.0, "Applied"),
            (3, *self.SC, 3.9, "Evaluated")],
            [{"key": "::", "company": self.JP[0], "role": self.JP[1], "status": "applied",
              "url": self.JP[2], "source": "writeback"}])
        assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co) == 0
        printed = capsys.readouterr().out
        assert "these roles shared one key" in printed
        assert f"{self.JP[0]} - {self.JP[1]} (recorded applied, applications.md Evaluated)" in printed
        assert f"{self.RU[0]} - {self.RU[1]} (nothing recorded, applications.md Applied)" in printed
        assert f"{self.SC[0]} - {self.SC[1]} (nothing recorded, applications.md Evaluated)" in printed
        apps = co / "data" / "applications.md"
        assert [r["status"] for r in app_data.parse_applications(apps)] == \
            ["Evaluated", "Applied", "Evaluated"]                        # nothing marked
        assert self._offered(out) == [(self.SC[0], "")]
        assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co) == 0
        assert "shared one key" not in capsys.readouterr().out
        assert self._offered(out) == [(self.SC[0], "")]

    def test_an_old_pre_fill_is_not_read_as_the_agents(self, tmp_path, capsys):
        """The older build put the Russian role's filled form on the Japanese
        row, which ranked first. Read back, it recorded a form for a role
        nobody filled: no ready entry of this ledger has its key, so it is not
        read, on that run or any later one, and the form waiting is the one
        the entry names."""
        prefill = {"company": self.JP[0], "role": self.JP[1], "url": self.JP[2],
                   "status": "ready-to-submit", "resume_from": "ready-to-submit"}
        co, out = self._upgrade(tmp_path, [
            (1, *self.JP[:2], 4.6, "Evaluated"), (2, *self.RU[:2], 4.0, "Evaluated"),
            (3, *self.SC, 3.9, "Evaluated")],
            [{"key": "::", "company": self.RU[0], "role": self.RU[1],
              "status": "ready-to-submit", "url": self.RU[2], "source": "writeback"}],
            [prefill])
        assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co,
                           board="indeed") == 0           # a narrowed run rewrites nothing here
        assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co) == 0
        assert self._offered(out) == [(self.RU[0], "ready-to-submit"), (self.JP[0], ""),
                                      (self.SC[0], "")]
        ledger = {o["key"]: o["status"] for o in map(json.loads, filter(None, (
            out / handoff.DEFAULT_TRACKER_NAME).read_text(encoding="utf-8").splitlines()))}
        assert ledger == {handoff.role_key(*self.RU[:2]): "ready-to-submit"}

    def test_a_latin_waiting_form_survives_a_lost_ledger(self, tmp_path):
        """The work-order is a second record of a filled form: with
        role-status.jsonl gone, a Latin role's pre-fill still brings it back
        as waiting, as it always has. Only a row whose key moved is checked
        against the ledger."""
        co, out = self._upgrade(tmp_path, [
            (1, "Acme", "Data Analyst", 4.6, "Evaluated"), (2, "Globex", "SWE", 4.0, "Evaluated")],
            [], [{"company": "Acme", "role": "Data Analyst",
                  "url": "https://www.linkedin.com/jobs/view/101",
                  "status": "ready-to-submit", "resume_from": "ready-to-submit"}])
        (out / handoff.DEFAULT_TRACKER_NAME).unlink()
        assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co) == 0
        assert self._offered(out) == [("Acme", "ready-to-submit"), ("Globex", "")]

    def test_the_notice_is_said_before_the_ledger_is_stamped(self, tmp_path, capsys, monkeypatch):
        """It is said only on the run that stamps the ledger, so a run that
        stops after the stamp has still said it."""
        co, out = self._upgrade(tmp_path, [
            (1, *self.JP[:2], 4.6, "Evaluated"), (2, *self.RU[:2], 4.0, "Evaluated")],
            [{"key": "::", "company": self.JP[0], "role": self.JP[1], "status": "applied",
              "url": self.JP[2], "source": "writeback"}])

        def stop(*a, **k):
            raise KeyboardInterrupt
        monkeypatch.setattr(handoff, "build_sessions", stop)
        with pytest.raises(KeyboardInterrupt):
            handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co)
        assert "these roles shared one key" in capsys.readouterr().out
        stamps = [json.loads(line).get("keyed") for line in (out / handoff.DEFAULT_TRACKER_NAME)
                  .read_text(encoding="utf-8").splitlines()]
        assert stamps == [handoff.IDENTITY_RULE]

    def test_an_outcome_written_over_an_old_pre_fill_is_read(self, tmp_path):
        """What the person or the agent wrote over that pre-fill is what they
        did on that row's posting, and is recorded and marked as written."""
        co, out = self._upgrade(tmp_path, [
            (1, *self.JP[:2], 4.6, "Evaluated"), (2, *self.RU[:2], 4.0, "Evaluated")],
            [{"key": "::", "company": self.RU[0], "role": self.RU[1],
              "status": "ready-to-submit", "url": self.RU[2], "source": "writeback"}],
            [{"company": self.JP[0], "role": self.JP[1], "url": self.JP[2],
              "status": "applied", "resume_from": "ready-to-submit"}])
        assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co) == 0
        assert [r["status"] for r in app_data.parse_applications(co / "data" / "applications.md")] \
            == ["Applied", "Evaluated"]

    def test_a_latin_ledger_is_restamped_and_nothing_said(self, tmp_path, capsys):
        """Every copy's ledger predates the stamp, and a Latin name keys as it
        did: the first run stamps it and says nothing."""
        co, out = self._upgrade(tmp_path, [
            (1, "Acme", "Data Analyst", 4.6, "Evaluated"), (2, "Globex", "SWE", 4.0, "Evaluated")],
            [{"key": "acme::dataanalyst", "company": "Acme", "role": "Data Analyst",
              "status": "skipped", "source": "writeback"}])
        assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co) == 0
        assert "shared one key" not in capsys.readouterr().out
        assert self._offered(out) == [("Globex", "")]
        assert [json.loads(line)["keyed"] for line in (out / handoff.DEFAULT_TRACKER_NAME)
                .read_text(encoding="utf-8").splitlines()] == [handoff.IDENTITY_RULE]


class TestHandoffReadme:
    """The seeded agent-instructions README — generated from WRITEBACK_STATUSES so
    its status legend can't drift, and agent-agnostic (ships to every user)."""

    def test_covers_work_order_format_and_writeback_vocab(self):
        md = handoff.render_handoff_readme()
        assert "next-roles-" in md              # the per-site work-order files
        assert "role-status.jsonl" in md        # the tracker (don't hand-edit)
        for token, _ in handoff.WRITEBACK_STATUSES:
            assert token in md                  # the full writeback legend
        assert "cowork" not in md.lower()       # agent-agnostic

    def test_forbids_writing_self_id_answers_into_the_profile(self):
        """The README is rewritten on every bootstrap, so this reaches every
        handoff folder; the redaction behind it is defence in depth (#216)."""
        md = handoff.render_handoff_readme()
        assert "**Never** write self-identification answers" in md
        assert "voluntary disclosures" not in md

    def test_points_agent_at_the_living_profile(self):
        # The README must send the agent to the living master (PROFILE.md) and
        # say it's a document to grow — the whole point of Commit 2.
        md = handoff.render_handoff_readme()
        assert handoff.HANDOFF_PROFILE in md
        assert "grow" in md.lower() or "living" in md.lower()


class TestResumeRunbook:
    """The seeded résumé RUN_BOOK — the recipe (schema + fill target + rules + how
    to rebuild) a capable agent needs to rebuild/override a résumé. Docs only, no
    shipped code; agent-agnostic."""

    def test_documents_schema_fill_target_and_rebuild(self):
        rb = handoff.render_resume_runbook()
        for key in ("name", "summary", "skills", "experience", "projects", "education"):
            assert key in rb                       # the content-JSON schema
        assert handoff.HANDOFF_PROFILE in rb        # built from PROFILE.md
        assert "92" in rb and "96" in rb            # the fill target band
        assert "one page" in rb.lower()
        assert "--handoff-tailor" in rb             # how to rebuild via the pipeline
        assert "cowork" not in rb.lower()           # agent-agnostic

    def test_names_where_each_postings_resume_is_cached(self):
        rb = handoff.render_resume_runbook()
        assert "career-ops/output/kits/<id>/resume.pdf" in rb
        assert "<Company> - resume" not in rb


class TestBootstrapHandoffDir:
    """Create + seed the handoff directory. The instruction files (README,
    RUNBOOK) are OURS and are rewritten on every bootstrap — a submit-policy
    change must reach a folder that already exists, which is every folder after
    the first run — while PROFILE.md is the user's and is never clobbered.
    Idempotent (safe to call every run)."""

    def test_creates_dir_and_seeds_readme(self, tmp_path):
        out = tmp_path / "agent-home"
        readme = handoff.bootstrap_handoff_dir(out, career_ops=tmp_path / "nope")
        assert out.is_dir()
        assert readme == out / handoff.HANDOFF_README
        assert readme.read_text(encoding="utf-8") == handoff.render_handoff_readme(profile_seeded=False)

    def test_readme_and_runbook_say_when_there_is_no_profile_to_grow(self, tmp_path):
        """They told the agent to grow PROFILE.md before there was one; a file it
        wrote would then outrank the CV (#283)."""
        out = tmp_path / "agent-home"
        handoff.bootstrap_handoff_dir(out, career_ops=tmp_path / "nope")
        for name in (handoff.HANDOFF_README, handoff.HANDOFF_RESUME_RUNBOOK):
            text = (out / name).read_text(encoding="utf-8")
            assert "isn't seeded yet" in text and "Grow it" not in text
        (out / handoff.HANDOFF_PROFILE).write_text("# Jane\n", encoding="utf-8")
        handoff.bootstrap_handoff_dir(out, career_ops=tmp_path / "nope")
        assert "Grow it" in (out / handoff.HANDOFF_README).read_text(encoding="utf-8")
        assert "isn't seeded" not in (out / handoff.HANDOFF_RESUME_RUNBOOK).read_text(encoding="utf-8")

    def test_rewrites_readme_and_runbook_but_preserves_profile(self, tmp_path):
        out = tmp_path / "agent-home"
        out.mkdir()
        (out / handoff.HANDOFF_README).write_text("stale instructions", encoding="utf-8")
        (out / handoff.HANDOFF_RESUME_RUNBOOK).write_text("stale recipe", encoding="utf-8")
        (out / handoff.HANDOFF_PROFILE).write_text("# my grown profile", encoding="utf-8")
        handoff.bootstrap_handoff_dir(out)
        assert (out / handoff.HANDOFF_README).read_text(encoding="utf-8") == \
            handoff.render_handoff_readme()
        assert (out / handoff.HANDOFF_RESUME_RUNBOOK).read_text(encoding="utf-8") == \
            handoff.render_resume_runbook()
        assert (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8") == "# my grown profile"

    def test_policy_change_reaches_an_existing_folder(self, tmp_path):
        # The README states the active policy; the whole point of rewriting it.
        out = tmp_path / "agent-home"
        nope = tmp_path / "nope"
        handoff.bootstrap_handoff_dir(out, policy="stop-before-submit", career_ops=nope)
        handoff.bootstrap_handoff_dir(out, policy="submit-all", career_ops=nope)
        md = (out / handoff.HANDOFF_README).read_text(encoding="utf-8")
        assert "`submit-all` — " in md and "**(active)**" in md
        assert md == handoff.render_handoff_readme(policy="submit-all", profile_seeded=False)

    def test_seeds_the_resume_runbook(self, tmp_path):
        out = tmp_path / "agent-home"
        handoff.bootstrap_handoff_dir(out, career_ops=tmp_path / "nope")
        assert (out / handoff.HANDOFF_RESUME_RUNBOOK).read_text(encoding="utf-8") == \
            handoff.render_resume_runbook(profile_seeded=False)

    def test_idempotent(self, tmp_path):
        out = tmp_path / "agent-home"
        handoff.bootstrap_handoff_dir(out)
        handoff.bootstrap_handoff_dir(out)      # no error, still seeded
        assert (out / handoff.HANDOFF_README).exists()


# ── Living PROFILE.md — the browser agent's master, seeded from career-ops ─────
# A representative cv.md + profile.yml subset. The metrics are load-bearing: the
# entire point of the seeded fact bank is that quantitative results survive into
# the profile VERBATIM — dropping them was the #1 complaint about the old resume
# tailor, so the seed must never trim them.
_FIXTURE_CV = """# Jane Doe

## Professional Summary
Engineer who shipped an 840-star observability platform via an agentic workflow.

## Skills
Languages: Python · Go · SQL
Cloud & CI/CD: AWS · Docker · GitHub Actions

PROFESSIONAL EXPERIENCE
Initech  Aug 2022 – Sep 2023
Software Engineer  Chicago, IL
• Built Java/Spring APIs powering two launches — a loyalty-card opt-out (1M+ cardholders) and a retail card launch (millions); shipped to AWS ECS via CI/CD.
Globex  Apr 2025 – Present
Production Support Engineer  Plano, TX
• Kept mission-critical financial systems at 99.999% uptime on a 24/7 on-call rotation.
"""

# Distinctive, quantified strings that MUST reach the profile untouched.
_FIXTURE_CV_METRICS = ["840-star", "1M+ cardholders", "99.999% uptime", "24/7"]

_FIXTURE_PROFILE = {
    "candidate": {
        "full_name": "Jane Doe", "email": "jane@example.com",
        "phone": "+1 (555) 010-2030", "location": "Dallas, TX",
        "linkedin": "linkedin.com/in/jane-doe", "github": "github.com/janedoe",
    },
    "narrative": {
        "headline": "Software engineer building impactful products",
        "exit_story": "Passionate about shipping quality software.",
        "superpowers": ["Full-stack development", "Problem-solving"],
    },
    "target_roles": {"primary": ["AI Engineer", "Applied AI Engineer"]},
    "compensation": {"target_range": "$75K-$500K", "minimum": "$75K",
                     "location_flexibility": "Remote preferred"},
    "location": {"country": "United States", "city": "Dallas", "state": "Texas",
                 "timezone": "CST", "visa_status": "No sponsorship needed"},
    "work_authorization": {"citizenship": "US", "requires_sponsorship": False,
                           "work_permit_type": "Citizen"},
    "voluntary_disclosures": {
        "gender": "Male", "race_ethnicity": "Hispanic",
        "veteran_status": "I am not a protected veteran",
        "disability_status": "Yes, I have a disability (or previously had one)",
    },
}

# The sections the living master must always carry (case-insensitive substrings).
_PROFILE_SECTIONS = ["Identity", "Positioning", "fact bank", "Skills",
                     "Standing answers", "Tailoring", "grow"]

# The two grounded sources 3a folds in for comprehensiveness. article-digest.md
# carries per-project hero metrics + proof points with [TODO: confirm] flags on
# time-sensitive figures; _profile.md carries targeting/positioning context.
_FIXTURE_ARTICLE_DIGEST = """# Article Digest -- Proof Points

> **`[TODO: confirm]`** markers flag figures that are real but time-sensitive.

## Traceway -- Observability Platform
**Hero metrics:** Shipped a profiling subsystem across 3 merged PRs in ~3 days
with full Go test coverage. `[TODO: confirm]` 840-star repo.
**Proof points:**
- Three production PRs merged into a real OSS platform in roughly three days.
"""

# "Your Target Roles" duplicates profile.yml (dropped by section-select); "Your
# Adaptive Framing" is unique positioning content (kept).
_FIXTURE_PROFILE_MD = """# User Profile Context -- career-ops

## Your Target Roles
| Archetype | What they buy |
|-----------|---------------|
| AI Engineer | ARCHETYPE-BOILERPLATE that duplicates profile.yml |

## Your Adaptive Framing
Lead with agentic / AI-first framing; production backend depth as the foundation.

## Negotiation Scripts
- Anchor high; NEGOTIATION-SENTINEL not résumé material.
"""


class TestRenderProfileMd:
    """render_profile_md assembles the seed for the browser agent's living master
    from career-ops data (cv.md + profile.yml). Contract: every required section
    is present; metrics survive verbatim (the anti-regression core); the standing
    form-answers are filled from profile.yml; it degrades to a usable scaffold
    when a source is missing."""

    def _md(self, **kw):
        return handoff.render_profile_md(**kw)

    def test_has_all_master_sections(self):
        md = self._md(cv_md=_FIXTURE_CV, profile=_FIXTURE_PROFILE).lower()
        for section in _PROFILE_SECTIONS:
            assert section.lower() in md, f"missing section: {section}"

    @pytest.mark.parametrize("metric", _FIXTURE_CV_METRICS)
    def test_metrics_survive_verbatim(self, metric):
        # The user's #1 quality requirement: quantitative results are copied in
        # verbatim and never trimmed.
        assert metric in self._md(cv_md=_FIXTURE_CV, profile=_FIXTURE_PROFILE)

    def test_skills_seeded_from_cv(self):
        md = self._md(cv_md=_FIXTURE_CV, profile=_FIXTURE_PROFILE)
        assert "Python" in md and "AWS" in md

    def test_identity_from_profile(self):
        md = self._md(cv_md=_FIXTURE_CV, profile=_FIXTURE_PROFILE)
        assert "Jane Doe" in md and "jane@example.com" in md

    def test_standing_answers_from_profile(self):
        # The form-fill answers the agent needs on every application — work auth,
        # comp, location — sourced from profile.yml so the agent never has to
        # re-ask the user. Never the EEO self-ID answers (#165).
        md = self._md(cv_md=_FIXTURE_CV, profile=_FIXTURE_PROFILE)
        assert "$75K-$500K" in md                                    # comp target
        assert "CST" in md                                           # location/tz
        assert "Citizen" in md or "no sponsorship" in md.lower()     # work auth
        # Protected characteristics are deliberately NOT seeded here (#165): this
        # file supersedes the seeds as the evaluation profile, so a value written
        # here reaches the model that scores the candidate. The agent gets an
        # instruction instead of an answer.
        assert "I am not a protected veteran" not in md
        assert "Yes, I have a disability (or previously had one)" not in md
        assert "Self-identification" in md and "prefer not to answer" in md

    def test_scaffold_without_sources(self):
        # A fresh install with no cv.md / profile.yml still gets every heading +
        # the growth protocol, so the agent has a frame to fill in.
        md = self._md().lower()
        for section in _PROFILE_SECTIONS:
            assert section.lower() in md

    def test_partial_profile_does_not_crash(self):
        # A profile.yml missing most keys must still render (defensive .get).
        md = self._md(cv_md=_FIXTURE_CV, profile={"candidate": {"full_name": "Jane Doe"}})
        assert "Jane Doe" in md

    def test_growth_protocol_present(self):
        # The living-document instruction: the agent appends the facts/answers it
        # learns so the next run is smarter (the user's explicit ask).
        md = self._md(cv_md=_FIXTURE_CV, profile=_FIXTURE_PROFILE).lower()
        assert "grow" in md or "update this" in md or "living" in md


class TestProfileFactBankNeverDrops:
    """Regression: the fact bank must carry experience + metrics VERBATIM for any
    résumé layout — order of sections, heading style, all-caps skill labels. A
    structural-divider parser once dropped the whole experience block for these
    (metric loss is the exact failure the fact bank exists to prevent)."""

    def _md(self, cv):
        return handoff.render_profile_md(cv_md=cv, profile=_FIXTURE_PROFILE)

    def test_experience_first_then_trailing_section(self):
        # Experience above Skills, with a section (Certifications) AFTER Skills.
        cv = ("# Jane\n\n## Summary\nDid things.\n\n## Experience\n### Acme\n"
              "- Cut latency 40% and saved $2M\n\n## Skills\nPython · Go\n\n"
              "## Certifications\nAWS Certified\n")
        assert "Cut latency 40% and saved $2M" in self._md(cv)

    def test_skills_last_layout(self):
        cv = ("# Jane\n\n## Experience\n### Acme\n- Shipped X to 5M users\n\n"
              "## Skills\nPython · Go · AWS\n")
        md = self._md(cv)
        assert "Shipped X to 5M users" in md and "AWS" in md

    def test_allcaps_skill_labels_preserved(self):
        # Category labels ('BACKEND') / lone tokens are common in Skills blocks;
        # they must not be mistaken for a section boundary that eats the skills.
        cv = ("# Jane\n\n## Skills\nBACKEND\nPython · Go\nFRONTEND\nReact\n\n"
              "PROFESSIONAL EXPERIENCE\nAcme\n- Shipped X to 5M users\n")
        md = self._md(cv)
        assert "Python · Go" in md and "React" in md       # skills survive
        assert "Shipped X to 5M users" in md               # experience survives


class TestNothingAboveTheFirstJobIsLost:
    """The fact bank began at the first experience/projects heading, and only the
    Summary and Skills above it were carried elsewhere: a CV that lists its
    education, licences or an objective first lost them from the master that
    supersedes cv.md in evaluation."""

    CV = ("# Jane Doe\n\n+1 (555) 010-2030 | jane@example.com | Dallas, TX | "
          "[LinkedIn](https://linkedin.com/in/jane-doe)\n\n"
          "Notary public\n\n## Objective\nA steady day shift.\n\n## Summary\nCalm nurse.\n\n"
          "## Licenses\nRN, Texas\n\n## Skills\nEpic\n\n## Education\nTWU, BSN\n\n"
          "## Experience\nMercy Hospital\nSkills:\nTriage\n\n## Awards\nDaisy Award\n")

    def _parts(self, cv):
        md = handoff.render_profile_md(cv_md=cv, profile=_FIXTURE_PROFILE)
        bank = md.split("## Role fact bank")[1].split("## Skills inventory")[0]
        return md, bank, md.split("## Skills inventory")[1].split("## Standing answers")[0]

    def test_what_stands_above_the_first_job_reaches_the_fact_bank(self):
        md, bank, skills = self._parts(self.CV)
        for line in ("Notary public", "A steady day shift.", "RN, Texas", "TWU, BSN", "Mercy Hospital",
                     "Daisy Award"):
            assert bank.count(line) == 1, line
        # Carried by sections of their own, so not repeated here.
        assert md.count("Calm nurse.") == 1 and "Epic" in skills and "Epic" not in bank
        assert "# Jane Doe" not in bank.splitlines() and "jane@example.com" not in bank

    def test_a_skills_label_inside_a_job_is_not_the_skills_section(self):
        _, bank, skills = self._parts("## Experience\nMercy\nSkills:\nTriage\n\n## Skills\nEpic\n")
        assert "Triage" in bank and "Triage" not in skills and "Epic" in skills

    @pytest.mark.parametrize("heading", [
        "## TECHNICAL SKILLS", "## Core Competencies", "## Areas of Expertise:", "# Technologies"])
    def test_a_skills_section_by_another_name_fills_the_inventory(self, heading):
        """A Markdown résumé's cv.md keeps the person's own heading."""
        md, bank, skills = self._parts(self.CV.replace("## Skills", heading))
        assert "Epic" in skills and "Epic" not in bank and md.count("Epic") == 1
        assert "seed this from your résumé's Skills section" not in skills

    def test_a_skills_label_in_a_job_does_not_hide_that_section(self):
        _, bank, skills = self._parts("## Key Skills\nEpic\n\n## Experience\nMercy\nSkills\nTriage\n")
        assert "Epic" in skills and "Triage" in bank and "Triage" not in skills

    @pytest.mark.parametrize("line", ["### Technologies", "## Skills Trainer, Mercy College",
                                      "## Technical Skills Instructor", "Technical Skills"])
    def test_a_heading_that_is_not_a_skills_section(self, line):
        """A project's own, or a job title that starts with the word. The fact
        bank carries it, and the inventory doesn't."""
        _, bank, skills = self._parts(f"## Experience\nMercy\n\n{line}\nTriage\n")
        assert "Triage" in bank and "Triage" not in skills

    @pytest.mark.parametrize("job", ["### Skills Lab Consultant, Acme", "## Skills Trainer",
                                     "### Skills-Based Hiring Lead", "### Skills and Training Officer"])
    @pytest.mark.parametrize("heading", ["## Skills", "## SKILLS", "### Skills:", "## Technical Skills"])
    def test_a_job_title_does_not_replace_the_skills_section(self, job, heading):
        """The inventory was the first heading that began with "Skills", so such a
        job above the section took its place, and one anywhere hid a section
        by another name."""
        _, bank, skills = self._parts(
            f"## Experience\n{job}\nRan the lab\n\n{heading}\nEpic\n\n## Education\nTWU\n")
        assert "Epic" in skills and "Ran the lab" not in skills
        assert "Ran the lab" in bank and job.lstrip("# ") in bank

    def test_a_job_title_does_not_hide_a_plain_skills_line(self):
        _, bank, skills = self._parts(
            "# Jane\n\nSKILLS\nEpic\n\n## Experience\n### Skills Lab Consultant\nRan the lab\n")
        assert "Epic" in skills and "Ran the lab" in bank and "Ran the lab" not in skills

    @pytest.mark.parametrize("heading", [
        "## Skills & Tools", "## Skills, Tools and Platforms", "### Skills/Technologies", "## Skills and Abilities",
        "## Skills (technical)", "## Skills – clinical", "## Skills Overview", "### Skills Summary:",
        "## Skills · Tools", "## Skills at a Glance", "## Skills ##"])
    def test_a_longer_skills_heading_still_fills_the_inventory(self, heading):
        md, bank, skills = self._parts(self.CV.replace("## Skills", heading))
        assert "Epic" in skills and "Epic" not in bank and md.count("Epic") == 1

    @pytest.mark.parametrize("other", ["## Soft Skills", "## Key Strengths", "#### Skills", "### Skills & Tools"])
    @pytest.mark.parametrize("first", [True, False])
    def test_the_section_a_job_or_a_second_list_does_not_outrank(self, other, first):
        """"Skills & Tools" is the section, whichever other list says "Skills"
        more plainly or sits inside a job."""
        parts = ["## Skills & Tools\nEpic\n", f"{other}\nCalm\n"]
        _, bank, skills = self._parts("\n".join(parts if first else parts[::-1]) + "\n## Experience\nMercy\n")
        assert "Epic" in skills and "Calm" not in skills and "Calm" in bank

    @pytest.mark.parametrize("section", ["## Skills: Epic, Excel\nCHAA", "## Skills: Epic, Excel",
                                         "## Skills (Epic, Excel)", "## Skills – Epic, Excel"])
    def test_skills_written_on_the_heading_are_kept(self, section):
        _, bank, _ = self._parts(f"{section}\n\n## Experience\nMercy\n")
        assert all(line.lstrip("# ") in bank for line in section.splitlines())

    def test_a_second_skills_section_stays_in_the_fact_bank(self):
        _, bank, skills = self._parts(
            "## Technical Skills\nEpic\n\n## Soft Skills\nCalm\n\n## Experience\nMercy\n")
        assert "Epic" in skills and "Calm" in bank

    def test_a_skills_line_with_its_skills_on_it_is_kept(self):
        md, bank, _ = self._parts("# Jane\n\nSkills: Epic, Excel\nCHAA\n\n## Experience\nMercy\n")
        assert "Skills: Epic, Excel" in bank and "CHAA" in bank


class TestProfileRobustToMalformedYaml:
    """render_profile_md must not crash or emit garbage on a hand-edited /
    alternate-schema profile.yml (the docstring promises graceful degradation)."""

    def test_non_dict_section_does_not_crash(self):
        # target_roles authored as a bare list (not the {primary: [...]} dict).
        p = {"candidate": {"full_name": "Jane Doe"},
             "target_roles": ["AI Engineer", "Backend Engineer"]}
        md = handoff.render_profile_md(cv_md=_FIXTURE_CV, profile=p)
        assert "Jane Doe" in md

    def test_scalar_superpowers_not_split_per_character(self):
        p = {"candidate": {"full_name": "Jane Doe"},
             "narrative": {"superpowers": "Full-stack development"}}
        md = handoff.render_profile_md(cv_md=_FIXTURE_CV, profile=p)
        assert "Full-stack development" in md
        assert "F; u; l; l" not in md                       # not char-joined

    def test_string_requires_sponsorship_not_inverted(self):
        # A quoted "false" (vs the bool false) must NOT flip the legal work-auth
        # answer to "requires sponsorship".
        p = {**_FIXTURE_PROFILE,
             "work_authorization": {"citizenship": "US", "work_permit_type": "Citizen",
                                    "requires_sponsorship": "false"}}
        md = handoff.render_profile_md(cv_md=_FIXTURE_CV, profile=p)
        assert "US Citizen — no sponsorship required" in md


class TestTargetRoles:
    """handoff.target_roles — the candidate's own role families, read by the
    evaluator (archetype detection, North Star), the PROFILE.md seed and the
    wizard's prefill."""

    def test_archetypes_win_over_the_truncated_primary(self):
        p = {"target_roles": {"primary": ["A", "B"], "archetypes": [
            {"name": "A", "fit": "primary", "level": "mid/junior"},
            {"name": "B", "fit": "secondary"}, {"name": "C", "fit": "adjacent"}]}}
        assert handoff.target_roles(p) == [
            {"name": "A", "fit": "primary"},
            {"name": "B", "fit": "secondary"},
            {"name": "C", "fit": "adjacent"}]

    def test_primary_when_there_are_no_archetypes(self):
        assert handoff.target_roles({"target_roles": {"primary": ["Data analyst"]}}) == [
            {"name": "Data analyst", "fit": ""}]
        # a scalar primary is one role, not one per character
        assert [r["name"] for r in handoff.target_roles(
            {"target_roles": {"primary": "Data analyst"}})] == ["Data analyst"]

    def test_bare_name_archetypes_are_read(self):
        p = {"target_roles": {"archetypes": ["Outreach", " ", None, {"fit": "primary"}]}}
        assert [r["name"] for r in handoff.target_roles(p)] == ["Outreach"]

    @pytest.mark.parametrize("profile", [
        {}, {"target_roles": None}, {"target_roles": ["AI Engineer"]},
        {"target_roles": {"archetypes": "Outreach"}},     # scalar, not a list
        {"target_roles": {"archetypes": {"name": "X"}}},  # mapping, not a list
    ])
    def test_malformed_degrades_to_nothing(self, profile):
        assert handoff.target_roles(profile) == []

    def test_the_profile_seed_lists_every_role(self):
        """A seeded PROFILE.md used to read `primary`, which setup truncates to
        two, so roles 3+ never reached the browser agent's master (#209)."""
        md = handoff.render_profile_md(profile={"target_roles": {
            "primary": ["A", "B"], "archetypes": [{"name": "A"}, {"name": "B"}, {"name": "C"}]}})
        assert "- **Target roles:** A, B, C" in md


class TestProfileRicherSources:
    """3a: the seed is comprehensive AND accurate because it folds in ALL grounded
    career-ops sources — not just cv.md + profile.yml, but article-digest.md (hero
    metrics / proof points) and _profile.md (positioning) — verbatim."""

    def _md(self, **kw):
        base = dict(cv_md=_FIXTURE_CV, profile=_FIXTURE_PROFILE)
        base.update(kw)
        return handoff.render_profile_md(**base)

    def test_article_digest_metrics_and_proof_points_in_fact_bank(self):
        md = self._md(article_digest=_FIXTURE_ARTICLE_DIGEST)
        assert "3 merged PRs in ~3 days" in md              # hero metric, verbatim
        assert "Three production PRs merged" in md           # proof point, verbatim

    def test_confirm_markers_preserved(self):
        # The flag must survive in the FOLDED CONTENT — not just in our static
        # instruction header. Anchor on the flagged figure + require ≥2 markers
        # (header + content), so stripping the content marker fails the test.
        md = self._md(article_digest=_FIXTURE_ARTICLE_DIGEST)
        assert "840-star" in md
        assert md.count("[TODO: confirm]") >= 2

    def test_profile_md_unique_positioning_kept(self):
        md = self._md(profile_md=_FIXTURE_PROFILE_MD)
        assert "agentic / AI-first framing" in md            # Adaptive Framing kept

    def test_profile_md_drops_duplicative_and_offtopic_sections(self):
        # Section-select: the archetype table (dups profile.yml) and negotiation
        # scripts (not résumé material) are dropped; unique content stays.
        md = self._md(profile_md=_FIXTURE_PROFILE_MD)
        assert "ARCHETYPE-BOILERPLATE" not in md             # Your Target Roles dropped
        assert "NEGOTIATION-SENTINEL" not in md              # Negotiation Scripts dropped

    def test_embedded_source_headings_are_demoted(self):
        # A source's own H2s must nest UNDER our subsection, not collide with
        # PROFILE.md's top-level headings (no second "## Positioning", no stray
        # "## Traceway" / "## Your Adaptive Framing" at section level).
        md = self._md(article_digest=_FIXTURE_ARTICLE_DIGEST, profile_md=_FIXTURE_PROFILE_MD)
        assert "\n## Traceway" not in md and "Traceway" in md
        assert "\n## Your Adaptive Framing" not in md
        assert md.count("\n## Positioning") == 1             # only PROFILE.md's own

    def test_degrades_without_extra_sources(self):
        # article-digest / _profile.md absent (a bare install) → still renders every
        # section from cv.md + profile.yml, no crash, no empty enrichment headers.
        md = self._md().lower()
        for section in _PROFILE_SECTIONS:
            assert section.lower() in md
        assert "99.999% uptime" in self._md()               # cv fact bank intact

    def test_missing_extras_do_not_leave_dangling_headers(self):
        # Neither enrichment sub-section header may appear when its source is empty.
        md = self._md(article_digest="", profile_md="").lower()
        assert "article-digest" not in md                    # proof-points header gone
        assert "positioning context" not in md               # _profile.md header gone


class TestBootstrapSeedsProfile:
    """bootstrap_handoff_dir also seeds the living PROFILE.md next to the README —
    non-clobber (the agent grows it) and sourced from career-ops."""

    def _career_ops(self, tmp_path):
        import yaml
        co = tmp_path / "career-ops"
        (co / "config").mkdir(parents=True)
        (co / "modes").mkdir(parents=True)
        (co / "cv.md").write_text(_FIXTURE_CV, encoding="utf-8")
        (co / "config" / "profile.yml").write_text(
            yaml.safe_dump(_FIXTURE_PROFILE), encoding="utf-8")
        (co / "article-digest.md").write_text(_FIXTURE_ARTICLE_DIGEST, encoding="utf-8")
        (co / "modes" / "_profile.md").write_text(_FIXTURE_PROFILE_MD, encoding="utf-8")
        return co

    def test_seeds_profile_from_career_ops(self, tmp_path):
        co = self._career_ops(tmp_path)
        out = tmp_path / "agent-home"
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        text = (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8")
        assert "Jane Doe" in text
        assert "99.999% uptime" in text                    # cv.md metric
        assert "$75K-$500K" in text                        # profile.yml standing answer
        assert "I am not a protected veteran" not in text  # but never the EEO answers (#165)
        assert "Three production PRs merged" in text       # article-digest.md proof point
        assert "agentic / AI-first framing" in text        # _profile.md positioning
        # _load_profile_sources surfaces all four grounded sources end-to-end.

    def test_does_not_clobber_existing_profile(self, tmp_path):
        co = self._career_ops(tmp_path)
        out = tmp_path / "agent-home"
        out.mkdir()
        (out / handoff.HANDOFF_PROFILE).write_text(
            "# my grown profile\nlearned facts", encoding="utf-8")
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        assert (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8") == \
            "# my grown profile\nlearned facts"

    def test_nothing_to_seed_from_writes_no_profile(self, tmp_path):
        """Setup bootstraps before the wizard writes the CV. The page of
        placeholders it used to seed then won every reader over the real CV
        (#283), so with nothing to seed from there is no PROFILE.md yet; the
        README and runbook are still written."""
        out = tmp_path / "agent-home"
        handoff.bootstrap_handoff_dir(out, career_ops=tmp_path / "nope")
        assert not (out / handoff.HANDOFF_PROFILE).exists()
        assert (out / handoff.HANDOFF_README).exists()
        assert (out / handoff.HANDOFF_RESUME_RUNBOOK).exists()


# The self-ID lines of the no-source PROFILE.md seed from 2026-07-08 (#90) until
# 2026-09-10 (#175), its only difference from the seed written since.
_SELF_ID_2026_07 = ("- **Gender:** (add this)\n- **Race / ethnicity:** (add this)\n"
                    "- **Veteran status:** (add this)\n- **Disability status:** (add this)")


class TestUnfilledSeed:
    """A PROFILE.md seeded from no sources (#283): recognised exactly, so it can be
    replaced and skipped, and never confused with a profile anyone has touched."""

    @staticmethod
    def _handoff_with(tmp_path, text):
        out = tmp_path / "agent-home"
        out.mkdir()
        (out / handoff.HANDOFF_PROFILE).write_text(text, encoding="utf-8")
        return out

    def test_both_seeds_setup_ever_wrote_are_recognised(self):
        blank = handoff.render_profile_md()
        current = next(ln for ln in blank.splitlines() if ln.startswith("- **Self-identification"))
        older = blank.replace(current, _SELF_ID_2026_07)
        assert handoff.is_unfilled_seed(blank) and handoff.is_unfilled_seed(older)
        # Frozen at the two that reached disk: bootstrap no longer writes one.
        assert len(handoff._UNFILLED_SEED_SHA256) == 2

    def test_line_endings_and_trailing_space_do_not_matter(self):
        assert handoff.is_unfilled_seed(handoff.render_profile_md().replace("\n", "  \r\n"))

    def test_a_byte_order_mark_does_not_hide_it(self):
        assert handoff.is_unfilled_seed("\ufeff" + handoff.render_profile_md())

    def test_an_unreadable_profile_is_said_not_silently_skipped(self, tmp_path, capsys):
        p = tmp_path / handoff.HANDOFF_PROFILE
        p.write_bytes("# Jos\xe9".encode("cp1252"))
        assert handoff.read_profile_master(p) == ""
        assert "could not read" in capsys.readouterr().out

    def test_any_edit_makes_it_the_persons(self):
        blank = handoff.render_profile_md()
        assert not handoff.is_unfilled_seed(blank + "\n- Shipped the billing rewrite (-40% p95)\n")
        assert not handoff.is_unfilled_seed(blank.replace("(your name)", "Jane Doe"))
        assert not handoff.is_unfilled_seed(handoff.render_profile_md(profile={"candidate": {"full_name": "Jane"}}))
        assert not handoff.is_unfilled_seed("")

    def test_bootstrap_replaces_the_blank_seed_once_there_is_a_real_one(self, tmp_path, capsys):
        out = self._handoff_with(tmp_path, handoff.render_profile_md())
        co = tmp_path / "career-ops"
        co.mkdir()
        handoff.bootstrap_handoff_dir(out, career_ops=co)            # still nothing to seed from
        assert handoff.is_unfilled_seed((out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8"))
        (co / "cv.md").write_text(_FIXTURE_CV, encoding="utf-8")
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        assert "99.999% uptime" in (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8")
        assert "replaced the blank PROFILE.md" in capsys.readouterr().out

    def test_bootstrap_never_replaces_a_grown_seed(self, tmp_path):
        """The agent appended one fact to the blank seed: it is the person's now."""
        grown = handoff.render_profile_md() + "\n- Answered: willing to relocate to Austin\n"
        out = self._handoff_with(tmp_path, grown)
        co = tmp_path / "career-ops"
        co.mkdir()
        (co / "cv.md").write_text(_FIXTURE_CV, encoding="utf-8")
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        assert (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8") == grown

    def test_an_agent_write_during_the_render_wins(self, tmp_path, monkeypatch):
        """Read again just before the swap: an agent that appended to the blank
        seed while the real one rendered has made it theirs."""
        blank = handoff.render_profile_md()
        out = self._handoff_with(tmp_path, blank)
        co = tmp_path / "career-ops"
        co.mkdir()
        (co / "cv.md").write_text(_FIXTURE_CV, encoding="utf-8")
        real = handoff._load_profile_sources

        def agent_writes_meanwhile(career_ops=None):
            (out / handoff.HANDOFF_PROFILE).write_text(blank + "\n- learned: open to Austin\n", encoding="utf-8")
            return real(career_ops)
        monkeypatch.setattr(handoff, "_load_profile_sources", agent_writes_meanwhile)
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        assert "open to Austin" in (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8")

    def test_prompts_never_send_the_agent_to_a_missing_profile(self, tmp_path):
        """It would write one, and that stub would outrank the CV (#283)."""
        wo = handoff.work_order_paths(tmp_path, "linkedin")[0]
        kickoff = handoff.kickoff_prompt(wo, board="linkedin")
        role = handoff.role_prompt("Acme", "SWE", "https://www.linkedin.com/jobs/view/1",
                                   profile=tmp_path / handoff.HANDOFF_PROFILE)
        for prompt in (kickoff, role):
            assert "isn't seeded yet" in prompt and "don't create or edit that file" in prompt
        # Still the blank seed (the bootstrap that would replace it could not run):
        # the agent would grow it, and a grown seed is never replaced.
        (tmp_path / handoff.HANDOFF_PROFILE).write_text(handoff.render_profile_md(), encoding="utf-8")
        assert "isn't seeded yet" in handoff.kickoff_prompt(wo, board="linkedin")
        (tmp_path / handoff.HANDOFF_PROFILE).write_text("# Jane\n", encoding="utf-8")
        assert "isn't seeded yet" not in handoff.kickoff_prompt(wo, board="linkedin")

    def test_resolve_skips_a_blank_seed_in_either_place(self, tmp_path):
        """The handoff folder's, and career-ops/PROFILE.md — what the cloud
        decodes PROFILE_MASTER_B64 to, so a blank seed the wizard uploaded
        stops winning there too."""
        out = self._handoff_with(tmp_path, handoff.render_profile_md())
        co = tmp_path / "career-ops"
        co.mkdir()
        (co / handoff.HANDOFF_PROFILE).write_text("CAREER-OPS COPY", encoding="utf-8")
        assert handoff.resolve_profile_md(co, out_dir=out) == "CAREER-OPS COPY"
        (co / handoff.HANDOFF_PROFILE).write_text(handoff.render_profile_md(), encoding="utf-8")
        assert handoff.resolve_profile_md(co, out_dir=out) == ""

    def test_evaluation_reads_the_real_cv_past_a_blank_seed(self, tmp_path, monkeypatch):
        """The defect end to end: with the blank seed present, the evaluator's
        prompt carried placeholders and not one line of the CV."""
        from pipeline._batch_common import eval_system_prompt
        out = self._handoff_with(tmp_path, handoff.render_profile_md())
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(out))
        co = tmp_path / "career-ops"
        co.mkdir()
        (co / "cv.md").write_text(_FIXTURE_CV, encoding="utf-8")
        prompt = eval_system_prompt(co)
        assert "99.999% uptime" in prompt and "(your name)" not in prompt


class TestSeedFollowsTheCv:
    """Until anyone edits it, PROFILE.md is still the seed and follows the CV it
    was built from; the first edit makes it the person's for good. Without this,
    a résumé uploaded after the first Save never reached evaluation."""

    @staticmethod
    def _co(tmp_path, cv):
        co = tmp_path / "career-ops"
        co.mkdir(exist_ok=True)
        (co / "cv.md").write_text(cv, encoding="utf-8")
        return co

    def test_an_unedited_seed_follows_a_new_cv(self, tmp_path, capsys):
        out = tmp_path / "agent-home"
        co = self._co(tmp_path, _FIXTURE_CV)
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        assert (out / handoff.HANDOFF_PROFILE_SEED_MARK).exists()
        before = (out / handoff.HANDOFF_PROFILE).stat().st_mtime_ns
        handoff.bootstrap_handoff_dir(out, career_ops=co)            # nothing changed: no rewrite
        assert (out / handoff.HANDOFF_PROFILE).stat().st_mtime_ns == before
        self._co(tmp_path, _FIXTURE_CV.replace("99.999% uptime", "99.95% uptime"))
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        text = (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8")
        assert "99.95% uptime" in text and "99.999% uptime" not in text
        assert "rebuilt PROFILE.md from your current résumé" in capsys.readouterr().out

    def test_a_lost_fingerprint_reads_as_edited(self, tmp_path, monkeypatch, capsys):
        """If the fingerprint can't be written the file is never rebuilt, rather
        than rebuilt later over someone's changes."""
        out = tmp_path / "agent-home"
        co = self._co(tmp_path, _FIXTURE_CV)
        real = handoff.atomic_write_text

        def fail_on_mark(path, text):
            if Path(path).name == handoff.HANDOFF_PROFILE_SEED_MARK:
                raise OSError("disk full")
            real(path, text)
        monkeypatch.setattr(handoff, "atomic_write_text", fail_on_mark)
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        assert "could not record" in capsys.readouterr().out
        assert not (out / handoff.HANDOFF_PROFILE_SEED_MARK).exists()
        monkeypatch.setattr(handoff, "atomic_write_text", real)
        seeded = (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8")
        self._co(tmp_path, _FIXTURE_CV.replace("99.999% uptime", "99.95% uptime"))
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        assert (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8") == seeded

    def test_an_edited_seed_is_the_persons(self, tmp_path):
        out = tmp_path / "agent-home"
        co = self._co(tmp_path, _FIXTURE_CV)
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        grown = (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8") + "\n- learned: open to Austin\n"
        (out / handoff.HANDOFF_PROFILE).write_text(grown, encoding="utf-8")
        self._co(tmp_path, _FIXTURE_CV.replace("99.999% uptime", "99.95% uptime"))
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        assert (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8") == grown

    def test_a_profile_with_no_fingerprint_is_never_rebuilt(self, tmp_path):
        """Seeded before the fingerprint existed: no way to tell it unedited."""
        out = tmp_path / "agent-home"
        out.mkdir()
        old = handoff.render_profile_md(cv_md=_FIXTURE_CV)
        (out / handoff.HANDOFF_PROFILE).write_text(old, encoding="utf-8")
        co = self._co(tmp_path, _FIXTURE_CV.replace("99.999% uptime", "99.95% uptime"))
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        assert (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8") == old

    def test_a_replaced_blank_seed_follows_the_cv_from_then_on(self, tmp_path):
        out = tmp_path / "agent-home"
        out.mkdir()
        (out / handoff.HANDOFF_PROFILE).write_text(handoff.render_profile_md(), encoding="utf-8")
        co = self._co(tmp_path, _FIXTURE_CV)
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        self._co(tmp_path, _FIXTURE_CV.replace("99.999% uptime", "99.95% uptime"))
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        assert "99.95% uptime" in (out / handoff.HANDOFF_PROFILE).read_text(encoding="utf-8")


class TestProfileAfterBootstrap:
    """profile_master_after_bootstrap: what PROFILE.md holds once bootstrap has
    run, without running it — an apply kit's page shows the standing answers
    before any build has seeded the folder. It must agree with bootstrap in
    every case, and write nothing."""

    @pytest.mark.parametrize("case", ["missing", "blank seed", "unedited, cv changed",
                                      "edited", "no fingerprint", "no sources"])
    def test_it_is_what_bootstrap_then_leaves(self, tmp_path, case):
        out = tmp_path / "agent-home"
        co = TestSeedFollowsTheCv._co(tmp_path, _FIXTURE_CV)
        profile = out / handoff.HANDOFF_PROFILE
        if case == "blank seed":
            out.mkdir()
            profile.write_text(handoff.render_profile_md(), encoding="utf-8")
        elif case in ("unedited, cv changed", "edited"):
            handoff.bootstrap_handoff_dir(out, career_ops=co)
            if case == "edited":
                profile.write_text(profile.read_text(encoding="utf-8") + "\n- learned: x\n",
                                   encoding="utf-8")
            TestSeedFollowsTheCv._co(tmp_path, _FIXTURE_CV.replace("99.999%", "99.95%"))
        elif case == "no fingerprint":
            out.mkdir()
            profile.write_text(handoff.render_profile_md(cv_md="# Old CV"), encoding="utf-8")
        elif case == "no sources":
            (co / "cv.md").unlink()
        snapshot = sorted((p, p.stat().st_mtime_ns) for p in tmp_path.rglob("*"))
        predicted = handoff.profile_master_after_bootstrap(out, career_ops=co)
        assert sorted((p, p.stat().st_mtime_ns) for p in tmp_path.rglob("*")) == snapshot
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        assert predicted == handoff.read_profile_master(profile)
        assert bool(predicted) is (case != "no sources")


class TestProfileReferencedInPrompts:
    """The kickoff (batch) and per-role prompts must both point the browser agent
    at the living PROFILE.md so it qualifies + tailors against it."""

    def test_kickoff_prompt_names_the_profile(self, tmp_path):
        wo = handoff.work_order_paths(tmp_path, "linkedin")[0]
        assert handoff.HANDOFF_PROFILE in handoff.kickoff_prompt(wo, board="linkedin")

    def test_role_prompt_names_the_profile(self):
        p = handoff.role_prompt("Acme", "SWE", "https://www.linkedin.com/jobs/view/1")
        assert handoff.HANDOFF_PROFILE in p


def test_a_relative_career_ops_path_is_read_from_the_repo_root(tmp_path, monkeypatch):
    """`.env.example` ships ./career-ops, and a hand-off started from another
    folder read, or seeded, a career-ops that was not there (#279)."""
    from pipeline.tracker_layout import career_ops_dir
    monkeypatch.setenv("CAREER_OPS_PATH", "./career-ops-test")
    monkeypatch.chdir(tmp_path)
    assert handoff._career_ops_dir() == career_ops_dir() == handoff.ROOT / "career-ops-test"
    assert handoff._career_ops_dir(tmp_path) == tmp_path


@pytest.mark.parametrize("module", ["handoff", "scrape", "bridge", "batch_evaluate"])
def test_no_stage_resolves_career_ops_path_for_itself(module):
    source = (handoff.ROOT / "pipeline" / f"{module}.py").read_text(encoding="utf-8")
    assert 'environ.get("CAREER_OPS_PATH"' not in source and "career_ops_dir()" in source


class TestDefaultResumeInPrompts:
    """Both prompts name the file to upload for a role with no tailored copy —
    "apply with your default resume" left the agent to guess, and on a
    Markdown-only copy the only résumé on disk is one no form accepts, so the
    upload is the PDF rendered from it (resume_text.RENDERED_RESUME_PDF)."""

    def _markdown_copy(self, tmp_path, monkeypatch, *, rendered=True):
        monkeypatch.delenv("RESUME_PATH", raising=False)
        monkeypatch.setattr(handoff, "ROOT", tmp_path)
        (tmp_path / "resumes").mkdir()
        (tmp_path / "resumes" / "resume.md").write_text("# Jane\n", encoding="utf-8")
        pdf = tmp_path / RENDERED_RESUME_PDF
        if rendered:
            pdf.parent.mkdir()
            pdf.write_bytes(b"%PDF")
            md = tmp_path / "resumes" / "resume.md"   # its bytes: write_text is \r\n on Windows
            (tmp_path / RENDERED_SOURCE_MARK).write_text(render_mark(md, md.read_bytes()),
                                                        encoding="utf-8")
        return pdf.resolve()

    def test_a_markdown_copy_uploads_the_rendered_pdf(self, tmp_path, monkeypatch):
        pdf = self._markdown_copy(tmp_path, monkeypatch)
        role = handoff.role_prompt("Acme", "SWE", "https://www.linkedin.com/jobs/view/1")
        assert f"upload the candidate's default résumé, {pdf}" in role
        assert "resume.md" not in role and "resumes/resume.docx" not in role
        wo = handoff.work_order_paths(tmp_path, "linkedin")[0]
        assert str(pdf) in handoff.kickoff_prompt(wo, board="linkedin")

    def test_no_upload_file_is_said_rather_than_guessed(self, tmp_path, monkeypatch):
        self._markdown_copy(tmp_path, monkeypatch, rendered=False)
        role = handoff.role_prompt("Acme", "SWE", "https://www.linkedin.com/jobs/view/1")
        assert "no résumé file on disk to upload" in role

    def test_every_run_brings_the_upload_pdf_up_to_date(self, tmp_path, monkeypatch, capsys):
        """A hand-edited resume.md must not leave the agent a stale PDF: the
        run re-renders before the kickoff prompts that name it are written,
        and says so when it cannot."""
        from pipeline import resume_markdown
        self._markdown_copy(tmp_path, monkeypatch, rendered=False)
        calls = []
        monkeypatch.setattr(resume_markdown, "ensure_base_pdf",
                            lambda root, source: calls.append((root, source))
                            or "LibreOffice was not found")
        handoff.run(queue_path=tmp_path / "none.jsonl", out_dir=tmp_path / "out",
                    career_ops=tmp_path / "career-ops")
        assert calls == [(tmp_path, (tmp_path / "resumes" / "resume.md").resolve())]
        assert "[handoff] LibreOffice was not found" in capsys.readouterr().out

    def test_the_candidates_tailoring_preferences_are_named_when_written(self, tmp_path, monkeypatch):
        """The agent tailors the rows with no pre-tailored copy itself, so it is
        pointed at the same preferences file the build-from-profile tailor reads."""
        self._markdown_copy(tmp_path, monkeypatch)
        co = tmp_path / "career-ops"
        wo = handoff.work_order_paths(tmp_path, "linkedin")[0]
        url = "https://www.linkedin.com/jobs/view/1"
        assert "tailoring preferences" not in handoff.kickoff_prompt(wo, board="linkedin",
                                                                     career_ops=co)
        guidance = co / "config" / "tailoring.md"
        guidance.parent.mkdir(parents=True)
        guidance.write_text("  \n", encoding="utf-8")          # blank: nothing to follow
        assert "tailoring preferences" not in handoff.role_prompt("Acme", "SWE", url, career_ops=co)
        guidance.write_text("Lead with outcomes.\n", encoding="utf-8")
        for prompt in (handoff.kickoff_prompt(wo, board="linkedin", career_ops=co),
                       handoff.role_prompt("Acme", "SWE", url, career_ops=co)):
            assert f"tailoring preferences in {guidance.resolve()}" in prompt
        # The UI passes its own tree; without one, CAREER_OPS_PATH as before.
        monkeypatch.setenv("CAREER_OPS_PATH", str(co))
        assert "tailoring preferences in" in handoff.role_prompt("Acme", "SWE", url)

    def test_a_tailored_copy_still_wins(self, tmp_path, monkeypatch):
        self._markdown_copy(tmp_path, monkeypatch)
        role = handoff.role_prompt("Acme", "SWE", "https://www.linkedin.com/jobs/view/1",
                                   resume=tmp_path / "Acme - resume.pdf")
        assert "Tailored resume:" in role and "default résumé" not in role

    def test_a_cover_letter_is_named_when_there_is_one(self, tmp_path, monkeypatch):
        self._markdown_copy(tmp_path, monkeypatch)
        url = "https://www.linkedin.com/jobs/view/1"
        letter = tmp_path / "kits" / "0123456789abcdef" / "cover.md"
        assert "Cover letter" not in handoff.role_prompt("Acme", "SWE", url)
        role = handoff.role_prompt("Acme", "SWE", url, cover=letter)
        assert f"Cover letter (use it where the form asks for one): {letter}" in role


class TestRunPerSiteSessions:
    """Integration: run() writes one next-roles-<site>.{jsonl,md} per site, a
    single shared role-status.jsonl, and folds agent writeback from the per-site
    files back into the tracker on the next run."""

    def test_run_seeds_readme_even_with_no_queue(self, tmp_path):
        # The dir is bootstrapped before the queue check, so a browser agent gets
        # the instructions even on the very first (empty) run.
        out = tmp_path / "handoff"
        rc = handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out,
                         career_ops=tmp_path / "none")
        assert rc == 1                          # no queue
        assert (out / handoff.HANDOFF_README).exists()

    def test_run_survives_unbootstrappable_out_dir(self, tmp_path):
        # A misconfigured out_dir (a file, not a dir) must not crash a no-queue run —
        # the bootstrap is best-effort; run() still returns 1 cleanly.
        bad = tmp_path / "handoff"
        bad.write_text("i am a file, not a dir", encoding="utf-8")
        rc = handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=bad,
                         career_ops=tmp_path / "none")
        assert rc == 1

    def _queue_file(self, tmp_path, rows):
        p = tmp_path / "evaluated-roles-by-score.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return p

    def _rows(self):
        return [
            {"num": "1", "score": 4.7, "company": "Curri", "role": "Software Engineer",
             "status": "Evaluated", "url": "https://www.linkedin.com/jobs/view/1"},
            {"num": "2", "score": 4.4, "company": "Oddball", "role": "Backend Engineer",
             "status": "Evaluated", "url": "https://www.indeed.com/viewjob?jk=a1"},
            {"num": "3", "score": 4.5, "company": "Glasso", "role": "Platform Engineer",
             "status": "Evaluated", "url": "https://www.glassdoor.com/job-listing/x"},
        ]

    def _companies(self, out, board):
        p = handoff.work_order_paths(out, board)[0]
        return [json.loads(l)["company"]
                for l in p.read_text(encoding="utf-8").strip().splitlines()]

    def test_writes_one_file_per_site_and_shared_tracker(self, tmp_path):
        out = tmp_path / "handoff"
        rc = handoff.run(queue_path=self._queue_file(tmp_path, self._rows()),
                         out_dir=out, career_ops=tmp_path / "no-career-ops")
        assert rc == 0
        assert self._companies(out, "linkedin") == ["Curri"]
        assert self._companies(out, "indeed") == ["Oddball"]
        assert self._companies(out, "glassdoor") == ["Glasso"]
        # Each site also gets its human-readable .md.
        assert handoff.work_order_paths(out, "linkedin")[1].exists()
        # One shared tracker; NO legacy combined next-roles.jsonl is produced.
        assert (out / handoff.DEFAULT_TRACKER_NAME).exists()
        assert not (out / handoff.WORK_ORDER_JSONL).exists()

    def test_empties_stale_site_file(self, tmp_path):
        out = tmp_path / "handoff"
        out.mkdir()
        # A leftover Indeed session from a previous run whose role is no longer
        # in the queue. This run's queue has only a LinkedIn role.
        stale = handoff.work_order_paths(out, "indeed")[0]
        stale.write_text(json.dumps({
            "rank": 1, "company": "GoneCorp", "role": "Old Role",
            "url": "https://www.indeed.com/viewjob?jk=old", "status": ""}) + "\n",
            encoding="utf-8")
        rows = [{"num": "1", "score": 4.7, "company": "Curri", "role": "Software Engineer",
                 "status": "Evaluated", "url": "https://www.linkedin.com/jobs/view/1"}]
        rc = handoff.run(queue_path=self._queue_file(tmp_path, rows),
                         out_dir=out, career_ops=tmp_path / "none")
        assert rc == 0
        assert self._companies(out, "linkedin") == ["Curri"]
        # The stale Indeed session is emptied so the agent won't re-work it.
        assert stale.read_text(encoding="utf-8").strip() == ""

    def test_narrow_board_writes_only_that_site(self, tmp_path):
        out = tmp_path / "handoff"
        out.mkdir()
        # A LinkedIn session the user built separately must survive a narrowed
        # Indeed-only build.
        li = handoff.work_order_paths(out, "linkedin")[0]
        li.write_text(json.dumps({"rank": 1, "company": "Keep", "role": "Me",
                                  "url": "https://www.linkedin.com/jobs/view/9",
                                  "status": ""}) + "\n", encoding="utf-8")
        rows = [{"num": "1", "score": 4.4, "company": "Oddball", "role": "Backend Engineer",
                 "status": "Evaluated", "url": "https://www.indeed.com/viewjob?jk=a1"}]
        rc = handoff.run(queue_path=self._queue_file(tmp_path, rows),
                         out_dir=out, board="indeed", career_ops=tmp_path / "none")
        assert rc == 0
        assert self._companies(out, "indeed") == ["Oddball"]
        assert "Keep" in li.read_text(encoding="utf-8")   # LinkedIn file untouched

    def test_session_summaries_lists_nonempty_sessions(self, tmp_path):
        out = tmp_path / "handoff"
        assert handoff.run(queue_path=self._queue_file(tmp_path, self._rows()),
                           out_dir=out, career_ops=tmp_path / "none") == 0
        summ = {s["board"]: s for s in handoff.session_summaries(out)}
        assert set(summ) == {"linkedin", "indeed", "glassdoor"}
        assert summ["linkedin"]["label"] == "LinkedIn"
        assert summ["linkedin"]["fresh"] == 1
        assert summ["linkedin"]["work_order"].endswith("next-roles-linkedin.jsonl")
        assert "next-roles-linkedin.jsonl" in summ["linkedin"]["kickoff"]
        # Only non-empty per-site sessions — never the legacy combined file (its
        # board tag "both" is absent from the set above), never an emptied site.
        assert all(s["fresh"] > 0 for s in summ.values())

    def test_agent_writeback_from_site_file_folds_into_tracker(self, tmp_path):
        out = tmp_path / "handoff"
        qf = self._queue_file(tmp_path, self._rows())
        assert handoff.run(queue_path=qf, out_dir=out, career_ops=tmp_path / "none") == 0
        # Agent applies to Curri and records it in the LinkedIn session file.
        li = handoff.work_order_paths(out, "linkedin")[0]
        obj = json.loads(li.read_text(encoding="utf-8").strip())
        obj["status"] = "applied"
        li.write_text(json.dumps(obj) + "\n", encoding="utf-8")
        # Next run folds that status into the shared tracker and drops the role.
        assert handoff.run(queue_path=qf, out_dir=out, career_ops=tmp_path / "none") == 0
        assert li.read_text(encoding="utf-8").strip() == ""   # Curri no longer fresh
        tracker = handoff.load_tracker(out / handoff.DEFAULT_TRACKER_NAME)
        curri = [t for t in tracker if t.key == handoff.role_key("Curri", "Software Engineer")]
        assert curri and curri[0].status == "applied"

    def test_narrow_build_empties_legacy_combined_file(self, tmp_path):
        out = tmp_path / "handoff"
        out.mkdir()
        # A pre-upgrade combined next-roles.jsonl on disk, plus a separate
        # LinkedIn session the user built earlier.
        legacy = out / handoff.WORK_ORDER_JSONL
        legacy.write_text(json.dumps({"rank": 1, "company": "OldCo", "role": "Old Role",
                                      "url": "https://www.indeed.com/viewjob?jk=old",
                                      "status": ""}) + "\n", encoding="utf-8")
        li = handoff.work_order_paths(out, "linkedin")[0]
        li.write_text(json.dumps({"rank": 1, "company": "Keep", "role": "Me",
                                  "url": "https://www.linkedin.com/jobs/view/9",
                                  "status": ""}) + "\n", encoding="utf-8")
        rows = [{"num": "1", "score": 4.4, "company": "Oddball", "role": "Backend Engineer",
                 "status": "Evaluated", "url": "https://www.indeed.com/viewjob?jk=a1"}]
        rc = handoff.run(queue_path=self._queue_file(tmp_path, rows),
                         out_dir=out, board="indeed", career_ops=tmp_path / "none")
        assert rc == 0
        assert self._companies(out, "indeed") == ["Oddball"]
        # The legacy combined file is never a valid session — emptied even on a
        # narrowed build (else a pre-upgrade file lingers and gets re-worked)...
        assert legacy.read_text(encoding="utf-8").strip() == ""
        # ...but the OTHER site's session the user built separately survives.
        assert "Keep" in li.read_text(encoding="utf-8")

    def test_empty_board_builds_all_sessions(self, tmp_path):
        # board="" is the same "all sites" sentinel as "both" (via _is_combined),
        # not a narrowed session literally named "".
        out = tmp_path / "handoff"
        rc = handoff.run(queue_path=self._queue_file(tmp_path, self._rows()),
                         out_dir=out, board="", career_ops=tmp_path / "none")
        assert rc == 0
        assert self._companies(out, "linkedin") == ["Curri"]
        assert self._companies(out, "indeed") == ["Oddball"]
        assert self._companies(out, "glassdoor") == ["Glasso"]
        assert not (out / handoff.WORK_ORDER_JSONL).exists()   # no stray "" session file

    def _career_ops_with_row(self, tmp_path, status="Evaluated"):
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(
            "# Applications Tracker\n\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            f"| 3 | 2026-07-01 | Acme | AI Engineer | 4.6/5 | {status} | X | [003](reports/003.md) "
            "| https://www.linkedin.com/jobs/view/3 |\n", encoding="utf-8")
        return co

    def _seed_applied_writeback(self, out):
        out.mkdir(exist_ok=True)
        handoff.work_order_paths(out, "linkedin")[0].write_text(json.dumps({
            "rank": 1, "company": "Acme", "role": "AI Engineer",
            "url": "https://www.linkedin.com/jobs/view/3", "status": "applied"}) + "\n",
            encoding="utf-8")

    def test_run_reflects_applied_writeback_into_applications_md(self, tmp_path):
        # The agent applied to a tracker role (status in a per-site work-order).
        # run() folds it into role-status.jsonl AND marks the tracker Applied +
        # queues a cloud override.
        co = self._career_ops_with_row(tmp_path)
        out = tmp_path / "handoff"
        self._seed_applied_writeback(out)
        assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co) == 0
        rows = {r["company"]: r for r in app_data.parse_applications(co / "data" / "applications.md")}
        assert rows["Acme"]["status_canonical"] == "Applied"                    # UI Kanban
        tracker = handoff.load_tracker(out / handoff.DEFAULT_TRACKER_NAME)
        assert any(t.key == handoff.role_key("Acme", "AI Engineer") and t.status == "applied"
                   for t in tracker)                                             # dedup ledger
        assert any(app_data.override_identity(v) == ("Acme", "AI Engineer")
                   for v in app_data.load_status_overrides().values())          # cloud push queue

    def test_run_tracker_sync_is_idempotent(self, tmp_path):
        co = self._career_ops_with_row(tmp_path)
        out = tmp_path / "handoff"
        self._seed_applied_writeback(out)
        # A scored-export queue so the re-run still has a queue after the tracker's
        # only row flips to Applied (the tracker-sourced queue would then be empty).
        q = tmp_path / "q.jsonl"
        q.write_text(json.dumps({"num": "3", "score": 4.6, "company": "Acme", "role": "AI Engineer",
                                 "url": "https://www.linkedin.com/jobs/view/3", "status": "Evaluated"}) + "\n",
                     encoding="utf-8")
        assert handoff.run(queue_path=q, out_dir=out, career_ops=co) == 0
        # Simulate a push clearing the override queue, then re-run: the role is
        # already Applied in role-status.jsonl, so nothing is re-queued.
        app_data.save_status_overrides({})
        assert handoff.run(queue_path=q, out_dir=out, career_ops=co) == 0
        assert app_data.load_status_overrides() == {}


# ── 8. Code-review fixes (2026-07-04, PR #86 high-recall round) ────────────────
class TestActionableIsAllowlist:
    """M2: a denylist of acted-on statuses failed OPEN — it omitted "Responded"
    (a real canonical state), so a role the employer already replied to came
    back as fresh. Only "Evaluated" is actionable (allowlist, matching
    role_select._PENDING_STATUSES)."""

    @pytest.mark.parametrize("status", ["Responded", "Interview", "Offer",
                                        "Discarded", "SKIP", "Applied", "Rejected"])
    def test_non_evaluated_queue_row_excluded(self, status):
        q = handoff.QueueRole(num="1", score=4.5, company="Acme", role="SWE",
                              url="https://www.linkedin.com/jobs/view/1", status=status)
        assert handoff.build_work_order([q], []) == []

    def test_evaluated_row_included(self):
        q = handoff.QueueRole(num="1", score=4.5, company="Acme", role="SWE",
                              url="https://www.linkedin.com/jobs/view/1", status="Evaluated")
        assert len(handoff.build_work_order([q], [])) == 1

    def test_tracker_responded_row_excluded(self, tmp_path):
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(
            "# Applications Tracker\n\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 1 | 2026-07-01 | Acme | SWE | 4.5/5 | Responded | X | [001](reports/001.md) | https://www.linkedin.com/jobs/view/1 |\n"
            "| 2 | 2026-07-01 | Globex | Dev | 4.2/5 | Evaluated | X | [002](reports/002.md) | https://www.linkedin.com/jobs/view/2 |\n",
            encoding="utf-8")
        rows = handoff.load_queue_from_tracker(co)
        assert [r.company for r in rows] == ["Globex"]     # Responded excluded


class TestReportPathThreaded:
    """M1: --handoff-tailor built resumes from JD text only because the tailor
    adapter dropped report_path — the evaluation report's proof-points that
    generate_for_job consumes were never passed. report flows queue -> item ->
    ApplyJob.report_path (report_base defaults to career_ops)."""

    def test_load_queue_reads_report(self, tmp_path):
        p = tmp_path / "q.jsonl"
        p.write_text(json.dumps({"num": "1", "score": 4.8, "company": "Acme",
                                 "role": "AI Engineer", "url": "u", "status": "Evaluated",
                                 "report": "reports/001-acme.md"}) + "\n", encoding="utf-8")
        assert handoff.load_queue(p)[0].report == "reports/001-acme.md"

    def test_report_flows_into_work_order_item(self):
        q = handoff.QueueRole(num="1", score=4.8, company="Acme", role="AI Engineer",
                              url="https://www.linkedin.com/jobs/view/1", status="Evaluated",
                              report="reports/001-acme.md")
        assert handoff.build_work_order([q], [])[0].report == "reports/001-acme.md"

    def test_tailor_passes_report_path_to_generate(self, monkeypatch, tmp_path):
        from pipeline import resume_content
        seen = {}
        monkeypatch.setattr(resume_content, "generate_for_job",
                            lambda co, job, **kw: seen.update(report_path=job.report_path) or None)
        fn = handoff._make_tailor_fn(tmp_path)
        fn(handoff.WorkOrderItem(rank=1, num="1", score=4.5, company="Acme", role="AI Engineer",
                                 board="linkedin", url="u",
                                 report="reports/001-acme.md"))
        assert seen["report_path"] == "reports/001-acme.md"

    def test_report_num_flows_from_the_tracker_to_the_tailor(self, monkeypatch, tmp_path):
        """The row's `[N]` rides beside the path (#162 follow-up): a dead link
        whose filename lost its number is resolvable by the UI and the merge-time
        repair, and the readers can only match that given the number."""
        from pipeline import resume_content
        co = tmp_path / "career-ops"; (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(
            "# Applications Tracker\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 7 | 2026-09-01 | Acme | Eng | 4.5/5 | Evaluated | ❌ | [271](reports/acme.md) "
            "| https://www.linkedin.com/jobs/view/1 — APPLY |\n", encoding="utf-8")
        q = handoff.load_queue_from_tracker(co)[0]
        assert (q.report, q.report_num) == ("reports/acme.md", "271")
        item = handoff.build_work_order([q], [])[0]
        assert item.report_num == "271"
        seen = {}
        monkeypatch.setattr(resume_content, "generate_for_job",
                            lambda co, job, **kw: seen.update(report_num=job.report_num) or None)
        handoff._make_tailor_fn(tmp_path)(item)
        assert seen["report_num"] == "271"


class TestLimitGuard:
    """L1: fresh[:limit] with no positivity check — --limit 0 emptied the
    work-order, --limit -3 dropped the 3 lowest. Non-positive means "no limit"
    (matching the UI-JS guard)."""

    def _queue(self, n):
        return [handoff.QueueRole(num=str(i), score=float(9 - i), company=f"C{i}",
                                  role="R", url=f"https://www.linkedin.com/jobs/view/{i}",
                                  status="Evaluated") for i in range(n)]

    @pytest.mark.parametrize("limit", [0, -3, None])
    def test_non_positive_limit_means_no_limit(self, limit):
        assert len(handoff.build_work_order(self._queue(3), [], limit=limit)) == 3

    def test_positive_limit_applies(self):
        assert len(handoff.build_work_order(self._queue(3), [], limit=2)) == 2


class TestResolveProfileMd:
    """resolve_profile_md() — Commit 4: locate the living PROFILE.md that drives
    evaluation. Prefers the handoff dir (where the browser agent grows PROFILE.md
    and the résumé builder already reads it), then career-ops/PROFILE.md (the
    target a later commit decodes the cloud PROFILE secret into), else "" so eval
    falls back to the cv.md / profile.yml / _profile.md / article-digest.md seeds."""

    def _co(self, tmp_path):
        co = tmp_path / "career-ops"
        co.mkdir()
        return co

    def test_prefers_handoff_dir(self, tmp_path, monkeypatch):
        handoff_dir = tmp_path / "handoff"
        handoff_dir.mkdir()
        (handoff_dir / "PROFILE.md").write_text("HANDOFF MASTER", encoding="utf-8")
        co = self._co(tmp_path)
        (co / "PROFILE.md").write_text("CAREER-OPS COPY", encoding="utf-8")
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(handoff_dir))
        assert handoff.resolve_profile_md(co) == "HANDOFF MASTER"

    def test_falls_back_to_career_ops(self, tmp_path, monkeypatch):
        handoff_dir = tmp_path / "handoff"
        handoff_dir.mkdir()                    # exists, but has no PROFILE.md
        co = self._co(tmp_path)
        (co / "PROFILE.md").write_text("CAREER-OPS COPY", encoding="utf-8")
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(handoff_dir))
        assert handoff.resolve_profile_md(co) == "CAREER-OPS COPY"

    def test_empty_when_neither_exists(self, tmp_path, monkeypatch):
        handoff_dir = tmp_path / "handoff"
        handoff_dir.mkdir()
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(handoff_dir))
        assert handoff.resolve_profile_md(self._co(tmp_path)) == ""

    def test_whitespace_only_master_skipped(self, tmp_path, monkeypatch):
        # a blank handoff PROFILE.md is ignored → fall through to career-ops
        handoff_dir = tmp_path / "handoff"
        handoff_dir.mkdir()
        (handoff_dir / "PROFILE.md").write_text("  \n\t\n", encoding="utf-8")
        co = self._co(tmp_path)
        (co / "PROFILE.md").write_text("REAL", encoding="utf-8")
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(handoff_dir))
        assert handoff.resolve_profile_md(co) == "REAL"

    def test_out_dir_arg_overrides_env(self, tmp_path, monkeypatch):
        env_dir = tmp_path / "env"
        env_dir.mkdir()
        (env_dir / "PROFILE.md").write_text("ENV", encoding="utf-8")
        arg_dir = tmp_path / "arg"
        arg_dir.mkdir()
        (arg_dir / "PROFILE.md").write_text("ARG", encoding="utf-8")
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(env_dir))
        assert handoff.resolve_profile_md(tmp_path / "co", out_dir=arg_dir) == "ARG"


# ── 9. Submit policy + ready-to-submit ─────────────────────────────────────────
READY = handoff.READY_STATUS


def _item(company, role, url, *, score=4.0, rank=1, resume_from="", easy_apply=False):
    return handoff.WorkOrderItem(
        rank=rank, num="1", score=score, company=company, role=role,
        board=handoff.board_of(url), url=url,
        status=resume_from, resume_from=resume_from, easy_apply=easy_apply,
    )


def _tracked(company, role, status, url=""):
    return handoff.TrackedRole(key=handoff.role_key(company, role), company=company,
                               role=role, status=status, url=url)


class TestSubmitPolicy:
    """HANDOFF_SUBMIT_POLICY: stop-before-submit by default (nothing is sent
    without the person seeing it); aliases accepted on read, never rendered; an
    unknown value degrades to the default with one warning, never to submit-all."""

    def test_default_is_stop_before_submit(self):
        assert handoff.submit_policy({}) == "stop-before-submit"
        assert handoff.DEFAULT_SUBMIT_POLICY == "stop-before-submit"
        assert list(handoff.SUBMIT_POLICIES) == ["stop-before-submit", "submit-all"]

    @pytest.mark.parametrize("value", list(handoff.SUBMIT_POLICIES))
    def test_each_id_reads_back(self, value):
        assert handoff.submit_policy({handoff.SUBMIT_POLICY_ENV: value}) == value

    @pytest.mark.parametrize("alias,canonical", [
        ("review", "stop-before-submit"), ("all", "submit-all"),
        # Submitted forms only on sites no agent is given now: the default is what is left.
        ("easy-apply", "stop-before-submit"), ("submit-easy-apply", "stop-before-submit"),
        ("Review", "stop-before-submit"), (" SUBMIT-ALL ", "submit-all"),
    ])
    def test_aliases_accepted_on_read(self, alias, canonical):
        assert handoff.submit_policy({handoff.SUBMIT_POLICY_ENV: alias}) == canonical
        assert handoff.canonical_policy(alias) == canonical

    def test_aliases_never_rendered(self):
        for alias in ("review", "easy-apply", "all"):
            assert f"`{alias}`" not in handoff.render_handoff_readme(policy=alias)
            assert f"`{alias}`" not in handoff.policy_line(alias)

    def test_unknown_falls_back_with_one_warning(self, capsys):
        handoff._warned_policies.clear()
        env = {handoff.SUBMIT_POLICY_ENV: "yolo-mode"}
        assert handoff.submit_policy(env) == "stop-before-submit"
        assert handoff.submit_policy(env) == "stop-before-submit"
        out = capsys.readouterr().out
        assert out.count("yolo-mode") == 1 and "stop-before-submit" in out
        assert handoff.canonical_policy("yolo-mode") is None

    def test_env_resolution_when_kwarg_is_none(self, monkeypatch):
        monkeypatch.setenv(handoff.SUBMIT_POLICY_ENV, "submit-all")
        assert "`submit-all`" in handoff.policy_line()
        assert "`submit-all`" in handoff.policy_line(None)

    def test_explicit_unknown_policy_raises(self):
        with pytest.raises(ValueError):
            handoff.policy_line("bogus")

    def test_policy_line_carries_id_and_gloss(self):
        for pid, gloss in handoff.SUBMIT_POLICIES.items():
            assert handoff.policy_line(pid).startswith(f"Submit policy: `{pid}` — {gloss}. ")


class TestStatusPrecedence:
    """Pinned numbers: applied 6 > handoff 5 > ready-to-submit 4 > drafted 3 >
    skipped 2 > claimed 1. A ready form outranks a claim and a skip (the work is
    done, waiting on a click) and loses to the two terminal outcomes. A claim is
    lowest because it expires (#178): a status that can expire must not outrank
    one that cannot, or the expiry takes the other with it."""

    def test_pinned(self):
        assert handoff.STATUS_PRECEDENCE == {
            "applied": 6, "handoff": 5, READY: 4, "drafted": 3, "skipped": 2, "claimed": 1,
        }

    @pytest.mark.parametrize("other,winner", [
        ("claimed", READY), ("skipped", READY), ("drafted", READY),
        ("applied", "applied"), ("handoff", "handoff"),
    ])
    def test_merge_resolves_by_precedence(self, other, winner):
        a, b = _tracked("Acme", "SWE", READY), _tracked("Acme", "SWE", other)
        assert handoff.merge_tracked([a], [b])[0].status == winner
        assert handoff.merge_tracked([b], [a])[0].status == winner

    @pytest.mark.parametrize("newer", ["skipped", "claimed", "drafted", "applied", "handoff"])
    def test_status_typed_over_a_ready_prefill_wins(self, newer):
        # The ledger's ready-to-submit is the previous run's pre-fill; a status
        # the person writes over it is newer by construction, so it wins even
        # when it ranks lower (skip/claimed/drafted) — reconcile applies it.
        ledger, typed = _tracked("Acme", "SWE", READY), _tracked("Acme", "SWE", newer)
        assert handoff._supersede_ready([ledger], [typed]) == []
        (t,) = handoff.reconcile("", [ledger], writeback=[typed])
        assert t.status == newer
        # An unchanged pre-fill (ready over ready) and every non-ready ledger entry survive.
        assert handoff._supersede_ready([ledger], [_tracked("Acme", "SWE", READY)]) == [ledger]
        other = _tracked("Acme", "SWE", "applied")
        assert handoff._supersede_ready([other], [_tracked("Acme", "SWE", "skipped")]) == [other]
        assert handoff._supersede_ready([ledger], [_tracked("Other", "SWE", newer)]) == [ledger]

    def test_ready_in_writeback_vocabulary(self):
        tokens = [t for t, _ in handoff.WRITEBACK_STATUSES]
        assert READY in tokens
        assert set(tokens) - {"skip:<reason>"} <= set(handoff.STATUS_PRECEDENCE)
        assert "login, CAPTCHA, verification code" in dict(handoff.WRITEBACK_STATUSES)["handoff"]

    @pytest.mark.parametrize("spelling", [READY, "ready", "Ready", "READY-TO-SUBMIT"])
    def test_load_writeback_accepts_ready_and_alias(self, tmp_path, spelling):
        wo = handoff.work_order_paths(tmp_path, "linkedin")[0]
        wo.write_text(json.dumps({"company": "Acme", "role": "SWE",
                                  "url": "https://www.linkedin.com/jobs/view/1",
                                  "status": spelling}) + "\n", encoding="utf-8")
        (t,) = handoff.load_writeback(wo)
        assert t.status == READY                    # canonical, never the alias
        (u,) = handoff.load_all_writeback(tmp_path)
        assert u.status == READY


class TestReadyReemittedFirst:
    """A tracked ready-to-submit role is NOT excluded: it comes back first, in
    score order among the ready ones, resume_from set and status pre-filled."""

    def _queue(self):
        return [
            handoff.QueueRole(num="1", score=4.9, company="Fresh", role="Top Dev",
                              url="https://www.linkedin.com/jobs/view/1", status="Evaluated"),
            handoff.QueueRole(num="2", score=4.1, company="Acme", role="SWE",
                              url="https://www.linkedin.com/jobs/view/2", status="Evaluated",
                              easy_apply=True),
            handoff.QueueRole(num="3", score=4.5, company="Globex", role="Dev",
                              url="https://www.linkedin.com/jobs/view/3", status="Evaluated"),
            handoff.QueueRole(num="4", score=3.0, company="Old", role="Gone",
                              url="https://www.linkedin.com/jobs/view/4", status="Evaluated"),
        ]

    def _tracker(self):
        return [_tracked("Acme", "SWE", READY), _tracked("Globex", "Dev", READY),
                _tracked("Old", "Gone", "applied")]

    def test_ready_first_then_fresh(self):
        items = handoff.build_work_order(self._queue(), self._tracker())
        assert [i.company for i in items] == ["Globex", "Acme", "Fresh"]   # ready by score, then fresh
        assert [i.rank for i in items] == [1, 2, 3]
        assert [i.resume_from for i in items] == [READY, READY, ""]
        assert [i.status for i in items] == [READY, READY, ""]            # pre-filled
        assert [i.easy_apply for i in items] == [False, True, False]      # flag threaded through

    def test_jsonl_carries_prefilled_status_and_flags(self):
        items = handoff.build_work_order(self._queue(), self._tracker())
        rows = [json.loads(l) for l in handoff.render_work_order_jsonl(items).splitlines()]
        assert rows[0]["status"] == READY and rows[0]["resume_from"] == READY
        assert rows[1]["easy_apply"] is True
        assert rows[2]["status"] == "" and rows[2]["resume_from"] == ""

    def test_ready_role_absent_from_queue_is_not_invented(self):
        tracker = self._tracker() + [_tracked("Vanished", "Role", READY)]
        items = handoff.build_work_order(self._queue(), tracker)
        assert "Vanished" not in [i.company for i in items]

    def test_limit_keeps_ready_rows(self):
        items = handoff.build_work_order(self._queue(), self._tracker(), limit=2)
        assert [i.company for i in items] == ["Globex", "Acme"]

    def test_sessions_put_ready_first_per_site(self):
        queue = self._queue() + [handoff.QueueRole(
            num="5", score=4.8, company="Indy", role="Backend",
            url="https://www.indeed.com/viewjob?jk=a", status="Evaluated")]
        sessions = handoff.build_sessions(queue, self._tracker() + [_tracked("Indy", "Backend", READY)])
        assert [i.company for i in sessions["linkedin"]] == ["Globex", "Acme", "Fresh"]
        assert sessions["indeed"][0].company == "Indy" and sessions["indeed"][0].rank == 1

    def test_the_export_carries_skip_decided_tolerantly(self, tmp_path):
        """#183: the scored export has no Notes cell to derive the Skip from, so
        it is read off the row — through `_truthy`, so a quoted "false" is not
        one — and a row without the key is no Skip."""
        q = tmp_path / "q.jsonl"
        q.write_text("".join(
            json.dumps({"num": str(n), "score": 4.0, "company": c, "role": "R",
                        "url": f"https://www.indeed.com/viewjob?jk={n}", **extra}) + "\n"
            for n, c, extra in ((1, "A", {"skip_decided": True}), (2, "B", {"skip_decided": "false"}),
                                (3, "C", {"skip_decided": "true"}), (4, "D", {}))), encoding="utf-8")
        queue = handoff.load_queue(q)
        assert [r.skip_decided for r in queue] == [True, False, True, False]
        assert [i.company for i in handoff.build_work_order(queue, [])] == ["B", "D"]

    def test_queue_readers_thread_easy_apply(self, tmp_path):
        q = tmp_path / "q.jsonl"
        q.write_text(json.dumps({"num": "1", "score": 4.0, "company": "A", "role": "R",
                                 "url": "https://www.indeed.com/viewjob?jk=1",
                                 "easy_apply": "true"}) + "\n" +
                     json.dumps({"num": "2", "score": 4.0, "company": "B", "role": "R",
                                 "url": "https://www.indeed.com/viewjob?jk=2",
                                 "easy_apply": "false"}) + "\n", encoding="utf-8")
        assert [r.easy_apply for r in handoff.load_queue(q)] == [True, False]
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 1 | 2026-07-01 | A | R | 4.6/5 | Evaluated | X | [1](reports/1.md) "
            "| https://www.indeed.com/viewjob?jk=1 |\n", encoding="utf-8")
        (co / "data" / "easy-apply-urls.txt").write_text(
            "https://www.indeed.com/viewjob?jk=1\n", encoding="utf-8")
        (r,) = handoff.load_queue_from_tracker(co)
        assert r.easy_apply is True


class TestLateWritebackReady:
    """drop_late_writeback decides on the (resume_from, late status) pair — see
    its docstring: membership alone deleted every re-emitted ready row at write
    time and made the work-order oscillate run to run."""

    URL = "https://www.linkedin.com/jobs/view/1"

    def _late_file(self, tmp_path, status):
        handoff.work_order_paths(tmp_path, "linkedin")[0].write_text(json.dumps({
            "company": "Acme", "role": "SWE", "url": self.URL, "status": status}) + "\n",
            encoding="utf-8")

    def _items(self, resume_from):
        return [_item("Acme", "SWE", self.URL, rank=1, resume_from=resume_from),
                _item("Globex", "Dev", "https://www.indeed.com/viewjob?jk=b", rank=2)]

    def test_unchanged_prefill_is_kept_with_rank(self, tmp_path):
        self._late_file(tmp_path, READY)
        kept, late = handoff.drop_late_writeback(self._items(READY), tmp_path)
        assert [(i.company, i.rank) for i in kept] == [("Acme", 1), ("Globex", 2)]
        assert [t.status for t in late] == [READY]              # still folded into the tracker

    @pytest.mark.parametrize("status", ["applied", "handoff", "skip:gone", "claimed"])
    def test_prefill_moved_on_is_dropped(self, tmp_path, status):
        self._late_file(tmp_path, status)
        kept, late = handoff.drop_late_writeback(self._items(READY), tmp_path)
        assert [(i.company, i.rank) for i in kept] == [("Globex", 1)]
        assert len(late) == 1

    def test_fresh_item_with_late_ready_is_dropped_and_tracked(self, tmp_path):
        self._late_file(tmp_path, READY)
        kept, late = handoff.drop_late_writeback(self._items(""), tmp_path)
        assert [i.company for i in kept] == ["Globex"]
        assert [(t.key, t.status) for t in late] == [(handoff.role_key("Acme", "SWE"), READY)]


class TestReadyRoundTrip:
    """run() twice with an untouched ready row: still first, still ready, and
    applications.md never learns about it (dedup-only)."""

    def _co(self, tmp_path):
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(
            "# Applications Tracker\n\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 1 | 2026-07-01 | Acme | AI Engineer | 4.6/5 | Evaluated | X | [1](reports/1.md) "
            "| https://www.linkedin.com/jobs/view/1 |\n"
            "| 2 | 2026-07-01 | Curri | Software Engineer | 4.9/5 | Evaluated | X | [2](reports/2.md) "
            "| https://www.linkedin.com/jobs/view/2 |\n", encoding="utf-8")
        return co

    def _rows(self, out):
        p = handoff.work_order_paths(out, "linkedin")[0]
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]

    def test_round_trip(self, tmp_path):
        co, out = self._co(tmp_path), tmp_path / "handoff"
        assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co) == 0
        rows = self._rows(out)
        assert [r["company"] for r in rows] == ["Curri", "Acme"]         # score order
        # The agent fills Acme's form and stops (short spelling, by hand).
        rows[1]["status"] = "ready"
        handoff.work_order_paths(out, "linkedin")[0].write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        for _ in range(2):                                              # untouched re-runs
            assert handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co) == 0
            rows = self._rows(out)
            assert [r["company"] for r in rows] == ["Acme", "Curri"]     # ready first
            assert rows[0]["status"] == READY and rows[0]["resume_from"] == READY
            assert rows[0]["rank"] == 1 and rows[1]["status"] == ""
        tracker = {t.key: t for t in handoff.load_tracker(out / handoff.DEFAULT_TRACKER_NAME)}
        assert tracker[handoff.role_key("Acme", "AI Engineer")].status == READY
        # Dedup-only: the tracker row is still Evaluated and no cloud override was queued.
        apps = {r["company"]: r for r in app_data.parse_applications(co / "data" / "applications.md")}
        assert apps["Acme"]["status_canonical"] == "Evaluated"
        assert app_data.load_status_overrides() == {}
        # The md lists it under the waiting-for-you heading, ahead of the fresh table.
        md = handoff.work_order_paths(out, "linkedin")[1].read_text(encoding="utf-8")
        assert md.index(handoff.READY_HEADING) < md.index("## Fresh roles")
        assert "1 fresh" in md and "1 to finish" in md

    def test_applied_after_ready_retires_the_row(self, tmp_path):
        co, out = self._co(tmp_path), tmp_path / "handoff"
        handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co)
        rows = self._rows(out)
        rows[1]["status"] = READY
        p = handoff.work_order_paths(out, "linkedin")[0]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co)
        rows = self._rows(out)
        rows[0]["status"] = "applied"                                   # the person clicked Submit
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        handoff.run(queue_path=tmp_path / "missing.jsonl", out_dir=out, career_ops=co)
        assert [r["company"] for r in self._rows(out)] == ["Curri"]
        apps = {r["company"]: r for r in app_data.parse_applications(co / "data" / "applications.md")}
        assert apps["Acme"]["status_canonical"] == "Applied"

    def _export(self, tmp_path):
        # The scored-export queue: its rows stay Evaluated whatever the agent
        # records, so a ready entry the ledger keeps would come back every run.
        q = tmp_path / "export.jsonl"
        q.write_text("\n".join(json.dumps(r) for r in (
            {"num": "1", "score": 4.6, "company": "Acme", "role": "AI Engineer",
             "url": "https://www.linkedin.com/jobs/view/1", "status": "Evaluated"},
            {"num": "2", "score": 4.9, "company": "Curri", "role": "Software Engineer",
             "url": "https://www.linkedin.com/jobs/view/2", "status": "Evaluated"},
        )) + "\n", encoding="utf-8")
        return q

    def _set(self, out, company, status):
        p = handoff.work_order_paths(out, "linkedin")[0]
        rows = self._rows(out)
        next(r for r in rows if r["company"] == company)["status"] = status
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    @pytest.mark.parametrize("queue_kind", ["export", "tracker"])
    def test_skip_typed_over_ready_retires_the_row(self, tmp_path, queue_kind):
        co, out = self._co(tmp_path), tmp_path / "handoff"
        q = self._export(tmp_path) if queue_kind == "export" else tmp_path / "missing.jsonl"
        run = lambda: handoff.run(queue_path=q, out_dir=out, career_ops=co)
        assert run() == 0
        self._set(out, "Acme", "ready")
        assert run() == 0
        assert self._rows(out)[0] == {**self._rows(out)[0], "company": "Acme", "status": READY}
        # The person decides against the re-emitted form and says so on its row.
        self._set(out, "Acme", "skip:not for me")
        for _ in range(2):                    # absent on the next run AND the one after
            assert run() == 0
            assert [r["company"] for r in self._rows(out)] == ["Curri"]
            tracker = {t.key: t for t in handoff.load_tracker(out / handoff.DEFAULT_TRACKER_NAME)}
            acme = tracker[handoff.role_key("Acme", "AI Engineer")]
            assert acme.status == "skipped" and acme.reason == "not for me"
        apps = {r["company"]: r for r in app_data.parse_applications(co / "data" / "applications.md")}
        assert apps["Acme"]["status_canonical"] == "SKIP"

    @pytest.mark.parametrize("newer", ["claimed", "drafted"])
    def test_claimed_or_drafted_over_ready_is_kept(self, tmp_path, newer):
        co, out = self._co(tmp_path), tmp_path / "handoff"
        q = self._export(tmp_path)
        run = lambda: handoff.run(queue_path=q, out_dir=out, career_ops=co)
        run(); self._set(out, "Acme", READY); run(); self._set(out, "Acme", newer); run()
        tracker = {t.key: t for t in handoff.load_tracker(out / handoff.DEFAULT_TRACKER_NAME)}
        assert tracker[handoff.role_key("Acme", "AI Engineer")].status == newer
        assert [r["company"] for r in self._rows(out)] == ["Curri"]   # excluded, not re-emitted

    def test_sync_ignores_ready(self, tmp_path):
        co = self._co(tmp_path)
        n = handoff.sync_tracker_statuses([_tracked("Acme", "AI Engineer", READY)],
                                          co / "data" / "applications.md")
        assert n == 0
        apps = {r["company"]: r for r in app_data.parse_applications(co / "data" / "applications.md")}
        assert apps["Acme"]["status_canonical"] == "Evaluated"


class TestClaimExpiry:
    """#178: `claimed` is written before the work, so a crashed session left its
    roles subtracted from every future work-order. A writeback claim nothing
    replaced expires HANDOFF_CLAIM_TTL_HOURS (default 12) after it was written
    (its file's last write, capped at the run's `now`), is pruned from the
    ledger, and its role comes back as an ordinary fresh row — named in the
    run's output. Every run here passes `now=`, the run's one clock; T0 is
    before the files' real mtimes, so the cap makes `now` the stamp unless a
    test sets the mtime itself."""

    T0 = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
    URL = "https://www.linkedin.com/jobs/view/1"
    ACME = handoff.role_key("Acme", "AI Engineer")
    STALE_LINE = "[handoff] re-offered 1 role(s) whose claim went stale (>12h; each returns on its site's next build): Acme - AI Engineer"

    def _co(self, tmp_path):
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 1 | 2026-10-01 | Acme | AI Engineer | 4.6/5 | Evaluated | X | [1](reports/1.md) "
            f"| {self.URL} |\n"
            "| 2 | 2026-10-01 | Curri | Software Engineer | 4.9/5 | Evaluated | X | [2](reports/2.md) "
            "| https://www.linkedin.com/jobs/view/2 |\n", encoding="utf-8")
        return co

    def _export(self, tmp_path):
        # The scored-export queue, whose rows stay Evaluated whatever is recorded.
        q = tmp_path / "export.jsonl"
        q.write_text("\n".join(json.dumps(r) for r in (
            {"num": "1", "score": 4.6, "company": "Acme", "role": "AI Engineer",
             "url": self.URL, "status": "Evaluated"},
            {"num": "2", "score": 4.9, "company": "Curri", "role": "Software Engineer",
             "url": "https://www.linkedin.com/jobs/view/2", "status": "Evaluated"},
        )) + "\n", encoding="utf-8")
        return q

    def _wo(self, out):
        return handoff.work_order_paths(out, "linkedin")[0]

    def _rows(self, out):
        return [json.loads(l) for l in self._wo(out).read_text(encoding="utf-8").splitlines()
                if l.strip()]

    def _write(self, out, rows):
        self._wo(out).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    def _set(self, out, company, status):
        rows = self._rows(out)
        next(r for r in rows if r["company"] == company)["status"] = status
        self._write(out, rows)

    def _append(self, out, status):
        """An Acme row the agent adds by hand — the per-role prompt's fallback
        row, or a session still holding a claim the last rebuild folded."""
        self._write(out, self._rows(out) + [
            {"company": "Acme", "role": "AI Engineer", "url": self.URL, "status": status}])

    def _ledger(self, out):
        return {t.key: t for t in handoff.load_tracker(out / handoff.DEFAULT_TRACKER_NAME)}

    def _claim(self, date="", source="writeback", status="claimed"):
        return handoff.TrackedRole(key=self.ACME, company="Acme", role="AI Engineer",
                                   status=status, url=self.URL, date=date, source=source)

    def _runner(self, tmp_path, queue_kind="tracker"):
        co, out = self._co(tmp_path), tmp_path / "handoff"
        q = self._export(tmp_path) if queue_kind == "export" else tmp_path / "missing.jsonl"

        def run(at, **kw):
            assert handoff.run(queue_path=q, out_dir=out, career_ops=co, now=at, **kw) == 0
            return [r["company"] for r in self._rows(out)]
        return run, out

    def _claimed_at(self, tmp_path, at, queue_kind="tracker"):
        """A run, then the agent claims Acme and dies; the next run (at `at`)
        folds the claim — the moment its clock starts."""
        run, out = self._runner(tmp_path, queue_kind)
        assert run(self.T0) == ["Curri", "Acme"]
        self._set(out, "Acme", "claimed")
        assert run(at) == ["Curri"]
        return run, out

    def test_load_writeback_stamps_claims_only(self, tmp_path):
        self._write(tmp_path, [{"company": c, "role": "R", "url": self.URL, "status": s}
                               for c, s in (("A", "claimed"), ("B", "applied"), ("C", "skip:no"),
                                            ("D", "handoff"), ("E", READY))])
        got = {t.company: t.date for t in handoff.load_writeback(self._wo(tmp_path), now=self.T0)}
        assert got == {"A": "2026-11-01T08:00:00+00:00", "B": "", "C": "", "D": "", "E": ""}
        # The real clock (no seam) gives a full, aware UTC stamp the expiry can age.
        (a,) = [t for t in handoff.load_writeback(self._wo(tmp_path)) if t.company == "A"]
        stamp = handoff._claim_stamp(a.date)
        assert stamp is not None and stamp.utcoffset() == timedelta(0)
        assert abs(datetime.now(timezone.utc) - stamp) < timedelta(minutes=5)

    def test_first_fold_date_survives_later_folds(self, tmp_path):
        folded = self.T0 + timedelta(hours=1)
        run, out = self._claimed_at(tmp_path, folded)
        assert self._ledger(out)[self.ACME].date == folded.isoformat()
        # A session still holding the claim is read again hours later (its row
        # is back in a file): the first-seen stamp is kept, not restarted.
        self._set(out, "Curri", "claimed")
        self._append(out, "claimed")
        assert run(folded + timedelta(hours=5)) == []
        ledger = self._ledger(out)
        assert ledger[self.ACME].date == folded.isoformat()
        assert ledger[handoff.role_key("Curri", "Software Engineer")].date == \
            (folded + timedelta(hours=5)).isoformat()

    def test_stale_claim_is_pruned_and_reoffered(self, tmp_path, capsys):
        folded = self.T0 + timedelta(hours=1)
        run, out = self._claimed_at(tmp_path, folded)
        assert run(folded + timedelta(hours=11, minutes=59)) == ["Curri"]   # still fresh
        assert "re-offered" not in capsys.readouterr().out
        assert run(folded + timedelta(hours=12)) == ["Curri", "Acme"]       # back, in score order
        assert self.STALE_LINE in capsys.readouterr().out.splitlines()
        assert self.STALE_LINE.isascii()                                    # cp1252 consoles
        # Pruned from the ledger, not merely skipped at build time — and back as
        # a FRESH row, never under the ready heading with a marker it hasn't earned.
        assert self.ACME not in self._ledger(out)
        acme = next(r for r in self._rows(out) if r["company"] == "Acme")
        assert acme["status"] == "" and acme["resume_from"] == ""
        md = handoff.work_order_paths(out, "linkedin")[1].read_text(encoding="utf-8")
        assert handoff.READY_HEADING not in md and "| Acme |" in md and "0 excluded" in md

    def test_reclaim_gets_a_fresh_clock(self, tmp_path, capsys):
        run, out = self._claimed_at(tmp_path, self.T0 + timedelta(hours=1))
        back = self.T0 + timedelta(hours=13)
        assert run(back) == ["Curri", "Acme"]
        capsys.readouterr()
        # A new session claims it again. The old stamp went with the pruned
        # entry, so this claim's clock starts at the run that reads it — had it
        # stayed in the ledger, the tie rule would have handed it the old one
        # and the run would have expired the live claim on the spot.
        self._set(out, "Acme", "claimed")
        assert run(back + timedelta(hours=1)) == ["Curri"]
        assert self._ledger(out)[self.ACME].date == (back + timedelta(hours=1)).isoformat()
        assert run(back + timedelta(hours=12)) == ["Curri"]                 # 11h into the new claim
        assert "re-offered" not in capsys.readouterr().out

    def _written_at(self, out, at):
        os.utime(self._wo(out), (at.timestamp(), at.timestamp()))

    def test_the_clock_starts_when_the_claim_was_written(self, tmp_path, capsys):
        """A session claims Acme just after a build and dies; with daily runs the
        claim is first READ a day later. Stamped at that read it stayed hidden
        another 12 h; stamped at the file's last write it is already stale."""
        run, out = self._runner(tmp_path)
        assert run(self.T0) == ["Curri", "Acme"]
        self._set(out, "Acme", "claimed")
        self._written_at(out, self.T0 + timedelta(minutes=5))
        assert run(self.T0 + timedelta(hours=24)) == ["Curri", "Acme"]
        assert self.STALE_LINE in capsys.readouterr().out.splitlines()

    def test_a_pruned_claim_still_on_disk_is_not_read_back(self, tmp_path, capsys):
        """A build narrowed to another site leaves this site's work-order, and the
        stale claim in it, on disk. The run's second read must not hand the claim
        back to the ledger with a new clock, or the next full build hides it."""
        run, out = self._runner(tmp_path)
        assert run(self.T0) == ["Curri", "Acme"]
        self._set(out, "Acme", "claimed")
        self._written_at(out, self.T0 + timedelta(minutes=5))
        run(self.T0 + timedelta(hours=13), board="indeed")    # linkedin's file is not rewritten
        assert self.ACME not in self._ledger(out)
        assert run(self.T0 + timedelta(hours=13, minutes=5)) == ["Curri", "Acme"]

    def test_undated_legacy_claim_starts_its_clock(self, tmp_path):
        # A ledger written before claims were stamped: no date, source writeback.
        run, out = self._runner(tmp_path)
        handoff.write_tracker(out / handoff.DEFAULT_TRACKER_NAME, [self._claim()])
        assert run(self.T0) == ["Curri"]
        assert self._ledger(out)[self.ACME].date == self.T0.isoformat()
        assert run(self.T0 + timedelta(hours=11)) == ["Curri"]
        assert run(self.T0 + timedelta(hours=12)) == ["Curri", "Acme"]

    def test_date_only_unparseable_and_non_writeback_stay(self):
        # Aged against a clock years later, none of these expire: a date with no
        # time of day (a JOB_LOG `## Claimed` line), an unparseable value, a
        # JOB_LOG claim whatever its date, and `handoff`, which never ages.
        late, old = datetime(2030, 1, 1, tzinfo=timezone.utc), "2026-01-01T00:00:00+00:00"
        entries = [self._claim("2026-01-01"), self._claim("last tuesday"),
                   self._claim("2026-01-01", source="claimed"), self._claim(old, source="claimed"),
                   self._claim(old, source="log_line"), self._claim(old, status="handoff")]
        dates = [t.date for t in entries]
        kept, expired = handoff._expire_stale_claims(entries, now=late, ttl_hours=12)
        assert kept == entries and expired == []
        assert [t.date for t in kept] == dates

    @pytest.mark.parametrize("dated", [True, False], ids=["dated", "undated"])
    def test_job_log_claim_stays_when_the_agent_also_claims_it(self, tmp_path, capsys, dated):
        # Undated is the case the source rule exists for: merge_tracked backfills
        # the JOB_LOG entry's empty date from the agent's stamped claim, so a rule
        # on the date's shape alone would age the person's own claim out.
        log = tmp_path / "JOB_LOG.md"
        log.write_text("## Claimed\n- **Acme — AI Engineer**" + (" 2026-11-01" if dated else "")
                       + "\n", encoding="utf-8")
        run, out = self._runner(tmp_path)
        assert run(self.T0, job_log=log) == ["Curri"]
        self._set(out, "Curri", "claimed")
        self._append(out, "claimed")
        assert run(self.T0 + timedelta(hours=1), job_log=log) == []
        assert run(self.T0 + timedelta(days=30), job_log=log) == ["Curri"]  # only the agent's claim aged
        stale = [l for l in capsys.readouterr().out.splitlines() if "re-offered" in l]
        assert stale == ["[handoff] re-offered 1 role(s) whose claim went stale (>12h; each returns on its site's next build): "
                         "Curri - Software Engineer"]

    @pytest.mark.parametrize("ttl", ["0", "-1"])
    def test_non_positive_ttl_disables(self, tmp_path, monkeypatch, capsys, ttl):
        monkeypatch.setenv(handoff.CLAIM_TTL_ENV, ttl)
        run, _ = self._claimed_at(tmp_path, self.T0 + timedelta(hours=1))
        assert run(self.T0 + timedelta(days=365)) == ["Curri"]
        assert "re-offered" not in capsys.readouterr().out
        # Disabled means untouched: an undated legacy entry is not stamped either.
        legacy = self._claim()
        assert handoff._expire_stale_claims([legacy], now=self.T0, ttl_hours=float(ttl)) == ([legacy], [])
        assert legacy.date == ""

    @pytest.mark.parametrize("raw,expected", [
        ("inf", 0.0), ("1e12", 0.0), ("-1", 0.0), ("0", 0.0),   # "never expire", without a crash
        ("nan", handoff.DEFAULT_CLAIM_TTL_HOURS), ("6", 6.0),
    ])
    def test_the_ttl_read_cannot_crash_the_build(self, monkeypatch, raw, expected):
        """timedelta raises on inf, nan and huge hours; inf is the obvious way to
        write "keep claims forever"."""
        monkeypatch.setenv(handoff.CLAIM_TTL_ENV, raw)
        assert handoff.claim_ttl_hours() == expected
        handoff._expire_stale_claims([self._claim(self.T0.isoformat())], now=self.T0,
                                     ttl_hours=handoff.claim_ttl_hours())

    def test_a_person_claim_is_not_absorbed_by_the_agents(self):
        """The ledger's writeback claim used to win the tie and keep source
        `writeback`, so the person's JOB_LOG claim expired with it."""
        agent = self._claim(self.T0.isoformat())
        log = "## Claimed\n- **Acme — AI Engineer**\n"
        (t,) = handoff.reconcile(log, [agent])
        assert t.source != "writeback"
        kept, expired = handoff._expire_stale_claims([t], now=self.T0 + timedelta(days=3), ttl_hours=12)
        assert kept == [t] and expired == []

    def test_the_agent_is_told_to_check_before_reapplying(self):
        """A session can submit and crash before writing `applied`; the role then
        comes back fresh, so every surface that explains expiry says to check."""
        for text in (handoff.render_handoff_readme(), handoff._WRITEBACK_FOLD_NOTE):
            assert "check the site's own list of your applications" in text

    def test_ttl_comes_from_the_env(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv(handoff.CLAIM_TTL_ENV, "0.5")
        folded = self.T0 + timedelta(hours=1)
        run, _ = self._claimed_at(tmp_path, folded)
        assert run(folded + timedelta(minutes=29)) == ["Curri"]
        assert run(folded + timedelta(minutes=30)) == ["Curri", "Acme"]
        assert "whose claim went stale (>0.5h; each returns on its site's next build): Acme - AI Engineer" in capsys.readouterr().out

    def test_a_skip_outranks_a_claim_from_any_source(self):
        """By precedence alone, so it holds for a JOB_LOG skip as much as for the
        agent's own writeback: the claim expires, the skip does not."""
        claim = self._claim("2026-11-01T09:00:00+00:00")
        (t,) = handoff.reconcile("", [claim], writeback=[self._claim(status="skipped")])
        assert t.status == "skipped"
        log = "## Skipped\n- **Acme — AI Engineer** not a fit\n"
        (t,) = handoff.reconcile(log, [], writeback=[claim])
        assert t.status == "skipped"
        # A claim over a claim is kept, with its date: that is the first-seen clock.
        again = self._claim("2026-11-01T15:00:00+00:00")
        assert handoff._supersede_ready([claim], [again]) == [claim]
        (t,) = handoff.reconcile("", [claim], writeback=[again])
        assert t.date == "2026-11-01T09:00:00+00:00"

    @pytest.mark.parametrize("queue_kind", ["export", "tracker"])
    def test_skip_appended_after_a_folded_claim_retires_the_role(self, tmp_path, queue_kind):
        # A rebuild folds Acme's claim mid-session (the row leaves the file), and
        # the agent then appends the per-role prompt's fallback row with its
        # skip. Were claimed to outrank skipped, the claim would keep the
        # ledger, and once it expired the export path (whose queue row stays
        # Evaluated) would re-offer a role the person had skipped.
        folded = self.T0 + timedelta(hours=1)
        run, out = self._claimed_at(tmp_path, folded, queue_kind)
        self._append(out, "skip:not for me")
        assert run(folded + timedelta(hours=1)) == ["Curri"]
        acme = self._ledger(out)[self.ACME]
        assert acme.status == "skipped" and acme.reason == "not for me"
        assert run(folded + timedelta(days=2)) == ["Curri"]                 # never re-offered


class TestPolicyText:
    """Every agent-facing surface states the policy: README section + legend,
    work-order header, kickoff prompt, per-role prompt (whose first line and
    fallback row follow the policy)."""

    @pytest.mark.parametrize("policy", list(handoff.SUBMIT_POLICIES))
    def test_readme_states_policy_and_legend(self, policy):
        md = handoff.render_handoff_readme(policy=policy)
        assert "## Submit policy" in md
        assert handoff.policy_line(policy) in md
        assert md.count("**(active)**") == 1 and f"`{policy}` — " in md
        assert f"- `{READY}` — " in md                       # the legend bullet
        assert "HANDOFF_SUBMIT_POLICY" in md                 # how to change it

    @pytest.mark.parametrize("policy", list(handoff.SUBMIT_POLICIES))
    def test_readme_tells_the_agent_not_to_submit_ready_rows(self, policy):
        # The README is addressed to the agent; the click on a ready row is the
        # candidate's, under every policy (a ready row can predate a policy change).
        md = handoff.render_handoff_readme(policy=policy)
        assert handoff.READY_AGENT_NOTE in md
        assert "do not submit them" in handoff.READY_AGENT_NOTE
        assert "until the candidate clicks Submit and records `applied`" in md
        assert "until you click Submit" not in md

    @pytest.mark.parametrize("policy", list(handoff.SUBMIT_POLICIES))
    def test_work_order_header_and_kickoff_state_policy(self, tmp_path, policy):
        md = handoff.render_work_order_md([], board="linkedin", total_queue=0, touched=0,
                                          policy=policy)
        assert handoff.policy_line(policy) in md
        wo = handoff.work_order_paths(tmp_path, "linkedin")[0]
        assert handoff.policy_line(policy) in handoff.kickoff_prompt(wo, board="linkedin", policy=policy)

    def test_role_prompt_first_line_and_fallback_by_policy(self):
        url = "https://www.linkedin.com/jobs/view/1"
        p = handoff.role_prompt("Acme", "SWE", url, policy="stop-before-submit")
        assert p.splitlines()[0] == ("Prepare this application through the browser and stop "
                                     f"before Submit; record `{READY}`.")
        assert json.dumps({"company": "Acme", "role": "SWE", "url": url, "status": READY}) in p
        p = handoff.role_prompt("Acme", "SWE", url, policy="submit-all")
        assert p.splitlines()[0] == "Apply to this role through the browser, then record the outcome."
        assert '"status": "applied"' in p

    def test_default_surfaces_are_stop_before_submit(self, tmp_path):
        # With no env (conftest clears it) every renderer defaults to the safe policy.
        wo = handoff.work_order_paths(tmp_path, "linkedin")[0]
        for text in (handoff.render_handoff_readme(),
                     handoff.kickoff_prompt(wo, board="linkedin"),
                     handoff.role_prompt("Acme", "SWE", "https://www.linkedin.com/jobs/view/1"),
                     handoff.render_work_order_md([], total_queue=0, touched=0)):
            assert "`stop-before-submit`" in text

    def test_fold_promise_states_the_exception(self, tmp_path):
        wo = handoff.work_order_paths(tmp_path, "linkedin")[0]
        for text in (handoff.render_handoff_readme(), handoff.kickoff_prompt(wo),
                     handoff.render_work_order_md([], total_queue=0, touched=0)):
            assert "never reappear — except" in text and READY in text


class TestReadyMd:
    def test_ready_section_easy_apply_tag_and_counters(self):
        items = [
            _item("Acme", "SWE", "https://www.linkedin.com/jobs/view/1", rank=1, resume_from=READY,
                  easy_apply=True),
            _item("Fresh", "Dev", "https://www.linkedin.com/jobs/view/2", rank=2),
        ]
        md = handoff.render_work_order_md(items, board="linkedin", total_queue=9, touched=3)
        assert "1 fresh LinkedIn roles (of 9 scored; 1 to finish, 3 excluded)." in md
        assert handoff.READY_HEADING in md and "## Fresh roles" in md
        # The block is read by the agent: it must say the click is not the agent's.
        block = md[md.index(handoff.READY_HEADING):md.index("## Fresh roles")]
        assert handoff.READY_AGENT_NOTE in block
        body = block.replace(handoff.READY_HEADING, "").replace(handoff.READY_AGENT_NOTE, "")
        assert "click Submit" not in body            # no instruction to click but the candidate's
        acme = next(l for l in md.splitlines() if "| Acme |" in l)
        assert f"| {handoff.EASY_APPLY_TAG} |" in acme
        fresh = next(l for l in md.splitlines() if "| Fresh |" in l)
        assert handoff.EASY_APPLY_TAG not in fresh
        assert md.index("| Acme |") < md.index("| Fresh |")

    def test_the_skip_count_is_stated_only_when_there_is_one(self):
        """#183: an Evaluated Skip is in the scored count and in none of the
        others, so the header says how many; a work-order with none reads as it
        did before."""
        items = [_item("Fresh", "Dev", "https://www.linkedin.com/jobs/view/2")]
        md = handoff.render_work_order_md(items, board="linkedin", total_queue=9, touched=3,
                                          skipped=2)
        assert ("1 fresh LinkedIn roles (of 9 scored; 0 to finish, 3 excluded, "
                "2 the evaluation decided to Skip).") in md
        md = handoff.render_work_order_md(items, board="linkedin", total_queue=9, touched=3)
        assert "1 fresh LinkedIn roles (of 9 scored; 0 to finish, 3 excluded)." in md

    def test_no_ready_rows_no_heading(self):
        md = handoff.render_work_order_md(
            [_item("Fresh", "Dev", "https://www.linkedin.com/jobs/view/2")],
            total_queue=1, touched=0)
        assert handoff.READY_HEADING not in md and "## Fresh roles" not in md
        assert "0 to finish, 0 excluded" in md
        assert handoff.READY_AGENT_NOTE not in md


class TestSessionSummariesReady:
    def test_fresh_and_ready_counted_apart(self, tmp_path):
        handoff.work_order_paths(tmp_path, "linkedin")[0].write_text(
            "\n".join(json.dumps(r) for r in (
                {"company": "A", "role": "R", "url": "u", "status": ""},
                {"company": "B", "role": "R", "url": "u", "status": READY},
                {"company": "C", "role": "R", "url": "u", "status": "ready"},
                {"company": "D", "role": "R", "url": "u", "status": "applied"},
            )) + "\n", encoding="utf-8")
        handoff.work_order_paths(tmp_path, "indeed")[0].write_text(
            json.dumps({"company": "E", "role": "R", "url": "u", "status": "applied"}) + "\n",
            encoding="utf-8")
        summ = {s["board"]: s for s in handoff.session_summaries(tmp_path)}
        assert set(summ) == {"linkedin"}                 # a fully recorded file is not a session
        assert summ["linkedin"]["fresh"] == 1 and summ["linkedin"]["ready"] == 2


class TestEnvExampleSubmitPolicy:
    """.env.example mirrors SUBMIT_POLICIES in a fixed shape — `#   <id>   <gloss>`
    per policy, then the assignment — so the docs can't drift from the constant."""
    LINE = re.compile(r"^#\s{3}([a-z-]+)\s{3,}(.+?)\s*$")
    INTRO = re.compile(r"One of \(id")

    def _block(self):
        text = (handoff.ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
        assign = next(i for i, l in enumerate(text)
                      if re.match(rf"^#?\s*{handoff.SUBMIT_POLICY_ENV}=", l))
        # The gloss lines are the LAST lines before the assignment, bounded above
        # by the "One of (id, then what it does)" intro — not the whole handoff
        # comment block, which runs ~20 lines up to the section banner and
        # would let any stray `#   word   text` line in it parse as a policy.
        start = assign
        while start > 0 and self.LINE.match(text[start - 1]):
            start -= 1
        assert start < assign, "no `#   <id>   <gloss>` lines directly above the assignment"
        assert self.INTRO.search(text[start - 1]), "gloss lines must follow the intro line"
        return text[start:assign], text[assign]

    def test_ids_glosses_and_default_mirror_the_constant(self):
        comment, assign = self._block()
        found = dict(m.groups() for l in comment if (m := self.LINE.match(l)))
        assert found == handoff.SUBMIT_POLICIES
        assert list(found) == list(handoff.SUBMIT_POLICIES)            # same order
        assert assign.split("=", 1)[1].strip() == handoff.DEFAULT_SUBMIT_POLICY


class TestClaimTtlMirrors:
    """The claim TTL's default is restated for humans in `.env.example` (as the
    commented `# HANDOFF_CLAIM_TTL_HOURS=<default>` line in the handoff block)
    and in README/QUICKSTART's status paragraph; the module constant is the
    source, so each restatement is held to it."""

    def test_env_example_line_equals_the_module_default(self):
        text = (handoff.ROOT / ".env.example").read_text(encoding="utf-8")
        start = text.index("# ── Browser-agent handoff")
        block = text[start:text.index("\n# ── ", start + 1)]
        found = re.findall(rf"^# {handoff.CLAIM_TTL_ENV}=(.*)$", block, re.M)
        assert len(found) == 1, f"one commented {handoff.CLAIM_TTL_ENV} line in the handoff block"
        assert float(found[0]) == handoff.DEFAULT_CLAIM_TTL_HOURS
        # ...and nowhere else, so a second, stale copy cannot hide outside it.
        assert len(re.findall(rf"^#?\s*{handoff.CLAIM_TTL_ENV}=", text, re.M)) == 1

    @pytest.mark.parametrize("doc", ["README.md", "QUICKSTART.md"])
    def test_docs_state_the_module_default(self, doc):
        text = (handoff.ROOT / doc).read_text(encoding="utf-8")
        paras = [p for p in text.split("\n\n") if handoff.CLAIM_TTL_ENV in p]
        assert len(paras) == 1, f"{doc}: one paragraph names {handoff.CLAIM_TTL_ENV}"
        assert f"{handoff.DEFAULT_CLAIM_TTL_HOURS:g} hours" in " ".join(paras[0].split())


# ── Out of area (#180) ───────────────────────────────────────────────────────

class TestOutOfArea:
    """A role the evaluation puts on-site or hybrid outside every commutable
    search-pass metro sorts BELOW every reachable role and is labelled in the
    `Where` column — demoted, never dropped. On the copy this came from, 20 of
    61 queued roles were in other metros and they held the top four ranks.
    """

    DFW = ["Dallas, TX"]

    def _q(self, company, score, **kw):
        return handoff.QueueRole(num="1", score=score, company=company, role="Coordinator",
                                 url="https://www.linkedin.com/jobs/view/9", **kw)

    def _report(self, mode, metro, state):
        return ("# Evaluacion\n\n## Machine Summary\n\n```yaml\n"
                f'final_decision: "Apply"\nwork_location:\n  mode: "{mode}"\n'
                f'  metro: "{metro}"\n  state: "{state}"\nhard_stops: []\n```\n')

    # ── ranking ──────────────────────────────────────────────────────────────

    def test_a_reachable_role_outranks_a_higher_scoring_one_elsewhere(self):
        away = self._q("UCAN", 4.8, area="On-site Chicago, IL")
        near = self._q("Metrocare", 4.1)
        items = handoff.build_work_order([away, near], [])
        assert [i.company for i in items] == ["Metrocare", "UCAN"]
        assert [i.rank for i in items] == [1, 2]

    def test_score_still_orders_within_each_group(self):
        q = [self._q("A", 4.0), self._q("B", 4.9),
             self._q("C", 4.2, area="On-site Chicago, IL"), self._q("D", 4.7, area="Hybrid Tucson, AZ")]
        assert [i.company for i in handoff.build_work_order(q, [])] == ["B", "A", "D", "C"]

    def test_it_is_demoted_not_dropped(self):
        (item,) = handoff.build_work_order(
            [self._q("UCAN", 4.8, area="On-site Chicago, IL")], [])
        assert item.score == 4.8 and item.url and item.area
        assert item.area == "On-site Chicago, IL"

    def test_ready_rows_are_not_reordered_by_area(self):
        """A filled form waiting on the person is past the point where "where is
        this job" is a reading-order question — and it must stay ahead of every
        fresh role, which is what the re-emit contract promises."""
        ready = handoff.TrackedRole(key=handoff.role_key("UCAN", "Coordinator"),
                                    company="UCAN", role="Coordinator",
                                    status=handoff.READY_STATUS)
        items = handoff.build_work_order(
            [self._q("UCAN", 4.0, area="On-site Chicago, IL"),
             self._q("Metrocare", 4.9)], [ready])
        assert [i.company for i in items] == ["UCAN", "Metrocare"]

    # ── rendering ────────────────────────────────────────────────────────────

    def test_the_md_says_where_and_why(self):
        items = handoff.build_work_order(
            [self._q("Metrocare", 4.9),
             self._q("UCAN", 4.8, area="On-site Chicago, IL")], [])
        md = handoff.render_work_order_md(items, board="linkedin", total_queue=2, touched=0)
        assert "| Where |" in md
        assert f"{handoff.OUT_OF_AREA_TAG} — On-site Chicago, IL" in md
        assert "The last 1 need someone on site" in md
        # The reachable row's cell is blank — a mark on every row is wallpaper.
        metrocare = [l for l in md.splitlines() if "Metrocare" in l][0]
        assert handoff.OUT_OF_AREA_TAG not in metrocare

    def test_a_work_order_with_nothing_out_of_area_reads_as_before(self):
        items = handoff.build_work_order([self._q("Metrocare", 4.9)], [])
        md = handoff.render_work_order_md(items, board="linkedin", total_queue=1, touched=0)
        assert handoff.OUT_OF_AREA_TAG not in md and "need someone on site" not in md

    def test_the_jsonl_carries_the_verdict_for_the_agent(self):
        items = handoff.build_work_order(
            [self._q("UCAN", 4.8, area="On-site Chicago, IL")], [])
        row = json.loads(handoff.render_work_order_jsonl(items).strip())
        # `area` alone — non-empty IS the verdict, and it says why, so the agent
        # needs no second key that could contradict it.
        assert row["area"] == "On-site Chicago, IL"
        reachable = json.loads(handoff.render_work_order_jsonl(
            handoff.build_work_order([self._q("Metrocare", 4.1)], [])).strip())
        assert reachable["area"] == ""

    # ── where the verdict comes from ────────────────────────────────────────

    def test_the_queue_row_carries_the_verdict_from_the_tracker(self, tmp_path):
        """No report is opened here: the evaluation recorded WHERE the role is in
        the row's Notes, and `data.parse_applications` turns that into `area`
        against the commutable area in effect — the same route `easy_apply`
        takes. That is what lets the UI, the digest and this ranker agree."""
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        header = ("| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
                  "|---|------|---------|------|-------|--------|-----|--------|-------|\n")
        (co / "data" / "applications.md").write_text(
            header
            + ("| 1 | 2026-09-14 | UCAN | Coordinator | 4.8/5 | Evaluated |  |  | "
               "https://www.linkedin.com/jobs/view/1 — Work location: On-site Chicago, IL — APPLY |\n")
            + ("| 2 | 2026-09-14 | Metrocare | Coordinator | 4.1/5 | Evaluated |  |  | "
               "https://www.linkedin.com/jobs/view/2 — Work location: On-site Dallas, TX — APPLY |\n")
            + ("| 3 | 2026-09-14 | Oldco | Coordinator | 4.9/5 | Evaluated |  |  | "
               "https://www.linkedin.com/jobs/view/3 — APPLY |\n"),
            encoding="utf-8")
        cfg = tmp_path / "search.yml"
        cfg.write_text("searches:\n  - location: Dallas, TX\n", encoding="utf-8")
        monkey = {"SEARCH_CONFIG": str(cfg)}
        import os
        old = {k: os.environ.get(k) for k in monkey}
        os.environ.update(monkey)
        try:
            queue = {q.company: q for q in handoff.load_queue_from_tracker(co)}
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.update({k: v})
        assert queue["UCAN"].area == "On-site Chicago, IL"
        assert queue["Metrocare"].area == ""
        # A row written before #180 carries no mark and is left where it was.
        assert queue["Oldco"].area == ""


class TestOutOfAreaIsNeverAutoSubmitted:
    """Demote-not-drop means the PERSON still decides — it cannot mean the agent
    submits an application to a city they cannot work in first. Under submit-all
    the prompt's first line used to say "apply and record applied" while the
    paragraph below said "confirm before applying", with the fallback row
    pre-filled `applied`: an agent had to pick, and the wrong one costs a real
    application.

    The recorded status is `handoff`, and that is the load-bearing part.
    `ready-to-submit` would have been worse than doing nothing: it is RE-EMITTED
    at the top of every later work-order under "form filled — click Submit", so
    it would invert the demotion one run later."""

    AREA = "On-site Chicago, IL"

    @pytest.mark.parametrize("policy", sorted(handoff.SUBMIT_POLICIES))
    def test_every_policy_hands_an_out_of_area_role_back_to_the_person(self, policy):
        p = handoff.role_prompt("UCAN", "Coordinator", "https://www.linkedin.com/jobs/view/1",
                                policy=policy, area=self.AREA)
        # The two surfaces that actually tell the agent what to do: the FIRST
        # line, and the status the fallback row is pre-filled with. Asserting
        # merely that a status word appears somewhere is vacuous — the legend
        # lists all five on every prompt whatever the policy.
        assert p.startswith(handoff._LEAD_OUT_OF_AREA), p.splitlines()[0]
        assert '"status": "handoff"' in p
        assert f'"status": "{handoff.READY_STATUS}"' not in p

    @pytest.mark.parametrize("policy", sorted(handoff.SUBMIT_POLICIES))
    def test_a_reachable_role_keeps_its_policy(self, policy):
        """The override is scoped to the out-of-area row, not a policy change."""
        plain = handoff.role_prompt("Metrocare", "Coordinator",
                                    "https://www.linkedin.com/jobs/view/2",
                                    policy=policy)
        expected = handoff._role_prompt_lead(policy)[0]
        assert plain.startswith(expected)

    def test_the_work_order_says_the_same_thing(self):
        items = handoff.build_work_order(
            [handoff.QueueRole(num="1", score=4.8, company="UCAN", role="Coordinator",
                               url="https://www.linkedin.com/jobs/view/1", area=self.AREA)], [])
        md = handoff.render_work_order_md(items, board="linkedin", total_queue=1, touched=0,
                                          policy="submit-all")
        assert "Do NOT prepare or submit these" in md
        # ...and it says WHY not ready-to-submit, since that is the trap.
        assert "`handoff`" in md and "comes back at the" in md


class TestScoredExportCarriesArea:
    def test_the_jsonl_queue_reads_area_when_the_export_supplies_it(self, tmp_path):
        """The tracker path derives the verdict from Notes; this path has no
        Notes cell, so it is read straight off the row or not at all."""
        p = tmp_path / "evaluated-roles-by-score.jsonl"
        p.write_text(
            json.dumps({"num": "1", "score": 4.8, "company": "UCAN", "role": "Coordinator",
                        "url": "https://www.linkedin.com/jobs/view/1",
                        "area": "On-site Chicago, IL"}) + "\n"
            + json.dumps({"num": "2", "score": 4.1, "company": "Metrocare", "role": "Coordinator",
                          "url": "https://www.linkedin.com/jobs/view/2"}) + "\n",
            encoding="utf-8")
        by_company = {q.company: q for q in handoff.load_queue(p)}
        assert by_company["UCAN"].area == "On-site Chicago, IL"
        assert by_company["Metrocare"].area == ""


class TestGateOffIsVisible:
    """`load_search_config` is deliberately total, so a missing file, a syntax
    error or a PyYAML-less venv all end as "no commutable metros" and every row
    comes back reachable — identical, in the output, to a candidate who can
    reach everything. This is a feature whose only failure mode is invisibility,
    so the two cases must not print the same line."""

    def _run(self, tmp_path, monkeypatch, capsys, config_text, extra_rows=""):
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        header = ("| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
                  "|---|------|---------|------|-------|--------|-----|--------|-------|\n")
        (co / "data" / "applications.md").write_text(
            header + ("| 1 | 2026-09-14 | UCAN | Coordinator | 4.8/5 | Evaluated |  |  | "
                      "https://www.linkedin.com/jobs/view/1 — "
                      "Work location: On-site Chicago, IL — APPLY |\n") + extra_rows,
            encoding="utf-8")
        cfg = tmp_path / "search.yml"
        cfg.write_text(config_text, encoding="utf-8")
        monkeypatch.setenv("SEARCH_CONFIG", str(cfg))
        handoff.run(queue_path=tmp_path / "none.jsonl", career_ops=co,
                    out_dir=tmp_path / "handoff", tracker=tmp_path / "role-status.jsonl")
        return capsys.readouterr().out

    def test_a_working_gate_names_the_metros_and_the_count(self, tmp_path, monkeypatch, capsys):
        out = self._run(tmp_path, monkeypatch, capsys, "searches:\n  - location: Dallas, TX\n")
        assert "out of area: 1 of 1" in out and "Dallas, TX" in out
        assert "gate OFF" not in out

    def test_an_excluded_skip_is_not_counted_as_sorted_last(self, tmp_path, monkeypatch, capsys):
        # An out-of-area evaluator Skip is in no work-order at all (#183), so the
        # "sorted last" count leaves it out.
        skip = ("| 2 | 2026-09-14 | Globex | Coordinator | 4.6/5 | Evaluated |  |  | "
                "https://www.linkedin.com/jobs/view/2 — Work location: On-site Chicago, IL"
                " — Decision: Skip — SKIP |\n")
        out = self._run(tmp_path, monkeypatch, capsys, "searches:\n  - location: Dallas, TX\n",
                        extra_rows=skip)
        assert "out of area: 1 of 2" in out

    @pytest.mark.parametrize("config_text", [
        "searches: [oh: no: wait\n",                            # malformed
        "searches:\n  - location: United States\n    is_remote: true\n",  # remote-only
        "",                                                      # empty
    ])
    def test_a_disabled_gate_says_so(self, tmp_path, monkeypatch, capsys, config_text):
        out = self._run(tmp_path, monkeypatch, capsys, config_text)
        assert "gate OFF" in out
        assert "out of area: 0 of" not in out

    def test_a_scored_export_without_the_field_is_also_a_disabled_gate(
            self, tmp_path, monkeypatch, capsys):
        """The other silent no-op: the tracker path derives the verdict from each
        row's Notes, the jsonl export has no Notes cell, so an export written
        without an `area` key demotes nothing — which must not print as "0 of N
        are out of area", the reading that says the gate looked and found none."""
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text("", encoding="utf-8")
        cfg = tmp_path / "search.yml"
        cfg.write_text("searches:\n  - location: Dallas, TX\n", encoding="utf-8")
        monkeypatch.setenv("SEARCH_CONFIG", str(cfg))
        export = tmp_path / "evaluated-roles-by-score.jsonl"
        export.write_text(json.dumps({
            "num": "1", "score": 4.8, "company": "UCAN", "role": "Coordinator",
            "url": "https://www.linkedin.com/jobs/view/1"}) + "\n", encoding="utf-8")
        handoff.run(queue_path=export, career_ops=co, out_dir=tmp_path / "handoff",
                    tracker=tmp_path / "role-status.jsonl")
        out = capsys.readouterr().out
        assert "gate OFF" in out and "carries no `area` field" in out
        assert "out of area: 0 of" not in out


@pytest.mark.by_hand
class TestLinkedInAndIndeedAreByHand:
    """Both forbid automating an application, a form a person then submits
    included, so no agent is ever given a role there (BY_HAND_BOARDS)."""

    LINKS = ["https://www.linkedin.com/jobs/view/4100000001", "https://www.linkedin.com/comm/jobs/view/4100000001",
             "https://uk.linkedin.com/jobs/view/4100000001", "https://www.indeed.com/viewjob?jk=0123456789abcdef",
             "https://de.indeed.com/viewjob?jk=0123456789abcdef"]
    ELSEWHERE = "https://jobs.example.com/openings/7"

    def _co(self, tmp_path, *rows):
        co = tmp_path / "co"
        (co / "data").mkdir(parents=True, exist_ok=True)
        (co / "data" / "applications.md").write_text(
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|---|---|---|---|---|---|---|---|\n"
            + "".join(f"| {n} | 2026-12-01 | {company} | Analyst | 4.5/5 | Evaluated | ❌ | [{n:03d}](reports/{n:03d}-x.md)"
                      f" | {url} — good |\n" for n, company, url in rows), encoding="utf-8")
        return co

    def _run(self, tmp_path, co, **kw):
        out = tmp_path / "handoff"
        assert handoff.run(queue_path=tmp_path / "none.jsonl", out_dir=out, career_ops=co, **kw) == 0
        return out

    @pytest.mark.parametrize("url", LINKS)
    @pytest.mark.parametrize("policy", [*handoff.SUBMIT_POLICIES, "submit-easy-apply", None])
    def test_no_prompt_is_written_for_one_under_any_policy(self, url, policy):
        with pytest.raises(ValueError, match="yours to send"):
            handoff.role_prompt("Acme", "Analyst", url, policy=policy)

    def test_no_work_order_holds_one(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setenv(handoff.SUBMIT_POLICY_ENV, "submit-all")
        rows = [(n, f"Co {n}", url) for n, url in enumerate(self.LINKS, 1)]
        out = self._run(tmp_path, self._co(tmp_path, *rows, (9, "Globex", self.ELSEWHERE)))
        offered = [r for f in out.glob("next-roles*.jsonl") for r in handoff._iter_jsonl(f)]
        assert [r["company"] for r in offered] == ["Globex"]
        assert f"left out {len(self.LINKS)} role(s) on LinkedIn or Indeed" in capsys.readouterr().out

    @pytest.mark.parametrize("board", ["both", "linkedin", "other"])
    def test_a_file_from_before_is_emptied_and_never_offered(self, tmp_path, board):
        out = tmp_path / "handoff"
        out.mkdir()
        old = handoff.work_order_paths(out, "linkedin")[0]
        old.write_text(json.dumps({"company": "Acme", "role": "Analyst", "url": self.LINKS[0], "status": ""}) + "\n",
                       encoding="utf-8")
        assert handoff.session_summaries(out) == []                      # before any build
        self._run(tmp_path, self._co(tmp_path, (1, "Acme", self.LINKS[0]), (2, "Globex", self.ELSEWHERE)), board=board)
        assert list(handoff._iter_jsonl(old)) == []
        assert "Acme" not in old.with_suffix(".md").read_text(encoding="utf-8")

    def test_a_form_already_filled_in_there_is_named(self, tmp_path, capsys):
        """The person's to finish, and no work-order brings it back."""
        out = tmp_path / "handoff"
        out.mkdir()
        handoff.work_order_paths(out, "linkedin")[0].write_text(json.dumps(
            {"company": "Acme", "role": "Analyst", "url": self.LINKS[0], "status": READY}) + "\n", encoding="utf-8")
        self._run(tmp_path, self._co(tmp_path, (1, "Acme", self.LINKS[0]), (2, "Globex", self.LINKS[3])))
        said = capsys.readouterr().out
        assert f"already filled in, and yours to check and send: Acme - Analyst: {self.LINKS[0]}" in said
        assert "Globex" not in said

    def test_every_instruction_to_the_agent_says_so(self, tmp_path):
        rule = "Never open, fill in or submit an application on LinkedIn or Indeed"
        work_order = handoff.work_order_paths(tmp_path, "other")[0]
        for policy in handoff.SUBMIT_POLICIES:
            for text in (handoff.render_handoff_readme(policy=policy), handoff.kickoff_prompt(work_order, policy=policy),
                         handoff.role_prompt("Acme", "Analyst", self.ELSEWHERE, policy=policy),
                         handoff.render_work_order_md([], total_queue=0, touched=0, policy=policy)):
                assert rule in text


@pytest.mark.by_hand
class TestAFormThatChecksForBotsIsByHand:
    """An agent can't see a hidden check, so it is sent to none of the sites known to have one."""

    CHECKED = ["https://job-boards.greenhouse.io/acme/jobs/1", "https://jobs.ashbyhq.com/acme/1",
               "https://jobs.lever.co/acme/1", "https://apply.workable.com/acme/j/1", "https://acme.breezy.hr/p/1",
               "https://careers.acme.example/open?gh_jid=77"]
    SEEN = ["https://careers.acme.example/7", "https://acme.wd1.myworkdayjobs.com/x/job/1"]
    LI = "https://www.linkedin.com/jobs/view/4100000001"

    @pytest.fixture
    def co(self, tmp_path):
        (tmp_path / "co" / "data").mkdir(parents=True)
        return tmp_path / "co"

    rows = staticmethod(lambda co, *rows: TestTheEmployersOwnPosting.rows(co, *rows))
    build = staticmethod(lambda co, **kw: TestTheEmployersOwnPosting.build(co, **kw))

    @pytest.mark.parametrize("url", CHECKED)
    @pytest.mark.parametrize("policy", handoff.SUBMIT_POLICIES)
    def test_no_prompt_is_written_for_one(self, url, policy):
        with pytest.raises(ValueError, match="bot check.*yours to send"):
            handoff.role_prompt("Acme", "Analyst", url, policy=policy)

    def test_no_work_order_holds_one(self, co, capsys):
        self.rows(co, *((n, f"Co {n}", "Analyst", 4.5, url, "good") for n, url in enumerate([*self.CHECKED, *self.SEEN], 1)))
        assert [r["url"] for r in self.build(co)] == self.SEEN
        assert f"left out {len(self.CHECKED)} role(s)" in capsys.readouterr().out

    def test_nor_for_a_role_found_on_linkedin(self, co):
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"))
        TestTheEmployersOwnPosting.found(co, "Acme", "Analyst", self.LI, self.CHECKED[0])
        assert self.build(co) == []

    @pytest.mark.parametrize("board", ["both", "glassdoor"])
    def test_a_file_from_before_is_emptied_and_never_offered(self, co, board):
        out = co.parent / "handoff"
        out.mkdir()
        old = handoff.work_order_paths(out, "other")[0]
        old.write_text(json.dumps({"company": "Acme", "role": "Analyst", "url": self.CHECKED[0], "status": ""}) + "\n",
                       encoding="utf-8")
        assert handoff.session_summaries(out) == []
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.CHECKED[0], "good"))
        self.build(co, board=board)
        assert list(handoff._iter_jsonl(old)) == []

    def test_a_form_already_filled_in_is_named_and_kept_for_the_person(self, co, capsys):
        out = co.parent / "handoff"
        out.mkdir()
        handoff.work_order_paths(out, "other")[0].write_text(json.dumps(
            {"company": "Acme", "role": "Analyst", "url": self.CHECKED[0], "status": READY}) + "\n", encoding="utf-8")
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.CHECKED[0], "good"))
        assert self.build(co) == []
        assert f"already filled in, and yours to check and send: Acme - Analyst: {self.CHECKED[0]}" in capsys.readouterr().out

    def test_every_instruction_says_to_stop_at_a_sign_of_one(self):
        """And names the sites, since an employer's own page may lead to one."""
        for policy in handoff.SUBMIT_POLICIES:
            said = handoff.policy_line(policy)
            assert "sign of a bot check" in said and "greenhouse.io" in said and "breezy.hr" in said
            assert "myworkdayjobs.com" not in said

    def older(self, co, *rows):
        """A work-order for `other` from before the rule: (company, link, status)."""
        path = handoff.work_order_paths(co.parent / "handoff", "other")[0]
        path.parent.mkdir(exist_ok=True)
        items = [handoff.WorkOrderItem(rank=n, num=str(n), score=4.5, company=c, role="Analyst", board="other", url=url,
                                       status=status, resume_from=status if status == READY else "")
                 for n, (c, url, status) in enumerate(rows, 1)]
        path.write_text(handoff.render_work_order_jsonl(items), encoding="utf-8")
        path.with_suffix(".md").write_text(handoff.render_work_order_md(items, board="other", total_queue=3, touched=0),
                                           encoding="utf-8")
        return path

    def test_a_build_for_another_site_leaves_the_rest_of_the_session(self, co):
        path = self.older(co, ("Umbrella", self.SEEN[0], READY), ("Hooli", self.CHECKED[2], ""), ("Stark", self.SEEN[1], ""))
        self.rows(co, (1, "Umbrella", "Analyst", 4.5, self.SEEN[0], "good"), (2, "Hooli", "Analyst", 4.5, self.CHECKED[2], "good"),
                  (3, "Stark", "Analyst", 4.5, self.SEEN[1], "good"))
        self.build(co, board="glassdoor")
        assert [(r["company"], r["status"]) for r in handoff._iter_jsonl(path)] == [("Umbrella", READY), ("Stark", "")]
        md = path.with_suffix(".md").read_text(encoding="utf-8")
        assert "Stark" in md and "Umbrella" in md and "Hooli" not in md
        [session] = handoff.session_summaries(path.parent)
        assert (session["fresh"], session["ready"]) == (1, 1)

    def test_another_opening_is_not_taken_for_the_filled_form(self, co, capsys):
        self.older(co, ("Acme", self.CHECKED[0], READY))
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.CHECKED[0], "good"), (2, "Acme", "Analyst", 4.4, self.SEEN[0], "good"))
        for _ in range(2):
            assert self.build(co) == []
            said = capsys.readouterr().out
            assert f"already filled in, and yours to check and send: Acme - Analyst: {self.CHECKED[0]}" in said
            assert f"(row 2, 4.4/5): {self.SEEN[0]}" in said

    @pytest.mark.parametrize("hours", [1, 20])
    def test_one_an_agent_had_started_is_named_and_never_said_to_come_back(self, co, capsys, hours):
        self.older(co, ("Acme", self.CHECKED[0], "claimed"))
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.CHECKED[0], "good"))
        assert self.build(co, now=datetime.now().astimezone() + timedelta(hours=hours)) == []
        said = capsys.readouterr().out
        assert "re-offered" not in said
        assert f"may have sent it, so look at the site's own list of your applications first: Acme - Analyst: {self.CHECKED[0]}" in said

    @pytest.mark.parametrize("status,said", [("confirmed", "re-offered 1 role(s)"), ("closed", "an agent had started this one")])
    def test_one_started_at_the_employers_own_site(self, co, capsys, status, said):
        """It comes back there, unless that posting is no longer certain."""
        path = self.older(co, ("Acme", self.LI, "claimed"))
        path.write_text(json.dumps(next(handoff._iter_jsonl(path)) | {
            "url": self.SEEN[0], "found_as": "linkedin:4100000001"}) + "\n", encoding="utf-8")
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"))
        TestTheEmployersOwnPosting.found(co, "Acme", "Analyst", self.LI, self.SEEN[0], status)
        rows = self.build(co, now=datetime.now().astimezone() + timedelta(hours=20))
        assert [r["url"] for r in rows] == ([self.SEEN[0]] if status == "confirmed" else [])
        out = capsys.readouterr().out
        assert said in out and ("re-offered" in out) != ("had started" in out)

    def test_the_filled_form_named_is_the_right_opening(self, co, capsys):
        """The other opening of the title is by hand, and nobody filled it in."""
        self.older(co, ("Acme", self.SEEN[0], READY))
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.CHECKED[0], "good"), (2, "Acme", "Analyst", 4.4, self.SEEN[0], "good"))
        assert [(r["url"], r["status"]) for r in self.build(co)] == [(self.SEEN[0], READY)]
        assert "already filled in" not in capsys.readouterr().out

    def test_each_filled_form_of_a_title_is_named(self, co, capsys):
        """The ledger holds one; the build that empties the file is the last to know the other."""
        one, two = self.CHECKED[0], self.CHECKED[1]
        self.older(co, ("Acme", one, READY), ("Acme", two, READY))
        self.rows(co, (1, "Acme", "Analyst", 4.5, one, "good"), (2, "Acme", "Analyst", 4.4, two, "good"))
        assert self.build(co) == []
        said = capsys.readouterr().out
        assert all(f"yours to check and send: Acme - Analyst: {url}" in said for url in (one, two))

    def mark(self, co, num, status):
        """Moves card `num` on the board, by hand."""
        path = co / "data" / "applications.md"
        lines = [line.replace("| Evaluated |", f"| {status} |") if line.startswith(f"| {num} |") else line
                 for line in path.read_text(encoding="utf-8").split("\n")]
        path.write_text("\n".join(lines), encoding="utf-8")

    @pytest.mark.parametrize("filled", [CHECKED[0], SEEN[0]])
    @pytest.mark.parametrize("status", [READY, "claimed"])
    def test_another_opening_is_not_called_filled_in_or_started(self, co, capsys, filled, status):
        """The one that was has been sent, and its card says so."""
        self.older(co, ("Acme", filled, status))
        self.rows(co, (1, "Acme", "Analyst", 4.5, filled, "good"), (2, "Acme", "Analyst", 4.4, self.CHECKED[1], "good"))
        self.mark(co, 1, "Applied")
        for hours in (1, 20):
            assert self.build(co, now=datetime.now().astimezone() + timedelta(hours=hours)) == []
            said = capsys.readouterr().out
            assert not re.search("already filled in|had started|re-offered|send those yourself", said)
            assert f"(row 2, 4.4/5): {self.CHECKED[1]}" in said

    def test_one_moved_to_another_link_is_named_where_it_was_filled(self, co, capsys):
        self.older(co, ("Acme", self.SEEN[0], READY))
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.CHECKED[0], "good"))
        assert self.build(co) == []
        assert f"yours to check and send: Acme - Analyst: {self.SEEN[0]}" in capsys.readouterr().out

    def test_the_same_title_by_hand_is_not_a_second_application(self, co, capsys):
        """The agent has one opening, so the other is named as a likely copy of it."""
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.SEEN[0], "good"), (2, "Acme", "Analyst", 4.4, self.CHECKED[0], "good"),
                  (3, "Globex", "Clerk", 4.3, self.CHECKED[1], "good"))
        for status in ("", "applied"):
            self.build(co)
            said = capsys.readouterr().out
            assert f"(row 2, 4.4/5): {self.CHECKED[0]}" in said
            assert "left out 1 role(s) on LinkedIn or Indeed, or whose form checks for bots" in said
            TestTheEmployersOwnPosting.write(co, status or "applied")

    @pytest.mark.parametrize("old", [CHECKED[0], LI])
    def test_one_an_agent_may_have_sent_keeps_its_title_from_an_agent(self, co, capsys, old):
        path = self.older(co, ("Acme", old, "claimed"))
        path.rename(handoff.work_order_paths(path.parent, "linkedin" if "linkedin" in old else "other")[0])
        self.rows(co, (1, "Acme", "Analyst", 4.5, old, "good"), (2, "Acme", "Analyst", 4.4, self.SEEN[0], "good"))
        TestTheEmployersOwnPosting.found(co, "Acme", "Analyst", old, self.SEEN[1])
        for hours in (1, 20, 21):
            assert self.build(co, now=datetime.now().astimezone() + timedelta(hours=hours)) == []
            said = capsys.readouterr().out
            assert f"may have sent it, so look at the site's own list of your applications first: Acme - Analyst: {old}" in said
            assert f"(row 2, 4.4/5): {self.SEEN[0]}" in said

    def test_a_build_for_another_site_does_not_restart_a_claims_clock(self, co):
        path = self.older(co, ("Stark", self.SEEN[0], "claimed"), ("Hooli", self.CHECKED[0], ""))
        old = datetime.now().timestamp() - 20 * 3600
        os.utime(path, (old, old))
        self.rows(co, (1, "Stark", "Analyst", 4.5, self.SEEN[0], "good"), (2, "Hooli", "Analyst", 4.4, self.CHECKED[0], "good"))
        self.build(co, board="glassdoor")
        assert [(r["company"], r["status"]) for r in self.build(co)] == [("Stark", "")]

    def test_only_what_is_the_persons_to_send_is_counted(self, co, capsys):
        """Not one an agent has at the employer's site, nor one the evaluation decided to Skip."""
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"),
                  (2, "Hooli", "Analyst", 4.4, self.CHECKED[0], "Decision: Skip"))
        TestTheEmployersOwnPosting.found(co, "Acme", "Analyst", self.LI, self.SEEN[0])
        assert [r["company"] for r in self.build(co)] == ["Acme"]
        self.build(co, board="glassdoor")
        TestTheEmployersOwnPosting.write(co, "claimed")
        self.build(co)
        assert "send those yourself" not in capsys.readouterr().out

    @pytest.mark.parametrize("sent", [CHECKED[0], LI])
    @pytest.mark.parametrize("status", ["Applied", "Interview", "Rejected"])
    def test_one_the_person_applied_to_by_hand_is_not_offered_elsewhere(self, co, capsys, sent, status):
        self.rows(co, (1, "Acme", "Analyst", 4.5, sent, "good"), (2, "Acme, Inc.", "Analyst", 4.4, self.SEEN[0], "good"))
        self.mark(co, 1, status)
        assert self.build(co) == []
        assert f"(row 2, 4.4/5): {self.SEEN[0]}" in capsys.readouterr().out
        self.rows(co, (1, "Acme", "Analyst", 4.5, sent, "good"), (2, "Acme, Inc.", "Analyst", 4.4, self.SEEN[0], "good"))
        self.mark(co, 1, "Discarded")                    # a closed posting's twin may be the live one
        assert [r["url"] for r in self.build(co)] == [self.SEEN[0]]

    @pytest.mark.parametrize("sent, title, twin", [
        ("no link kept", "Analyst", "Analyst"), (LI, "Analyst", "Analyst (Payments)"), (LI, "Analyst (Remote)", "Analyst")])
    def test_a_twin_held_back_is_always_named(self, co, capsys, sent, title, twin):
        self.rows(co, (1, "Acme", title, 4.5, sent, "good"), (2, "Acme", twin, 4.4, self.SEEN[0], "good"),
                  (3, "Globex", "Clerk", 4.3, self.SEEN[1], "good"))
        self.mark(co, 1, "Applied")
        assert [r["company"] for r in self.build(co)] == ["Globex"]
        assert f"(row 2, 4.4/5): {self.SEEN[0]}" in capsys.readouterr().out

    def test_an_employers_posting_the_person_applied_to_is_not_given_for_another_card(self, co, capsys):
        """Both cards' kits name it, and only the board says it was sent."""
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"),
                  (2, "Acme Widgets", "Analyst", 4.4, TestTheEmployersOwnPosting.IN, "good"))
        for company, link in (("Acme", self.LI), ("Acme Widgets", TestTheEmployersOwnPosting.IN)):
            TestTheEmployersOwnPosting.found(co, company, "Analyst", link, self.SEEN[0])
        self.mark(co, 1, "Applied")
        assert self.build(co) == [] and "(row 2, 4.4/5)" in capsys.readouterr().out

    def test_a_form_whose_card_moved_is_not_another_cards(self, co, capsys):
        """Filled in on LinkedIn, its card now has a Greenhouse link."""
        self.older(co, ("Acme", self.LI, READY))
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.CHECKED[0], "good"), (2, "Acme", "Analyst", 4.4, self.SEEN[0], "good"))
        assert not [r for r in self.build(co) if r["status"]]
        assert f"yours to check and send: Acme - Analyst: {self.LI}" in capsys.readouterr().out

    def test_a_filled_form_comes_back_beside_a_twin_that_was_sent(self, co):
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"), (2, "Acme", "Analyst", 4.4, self.CHECKED[0], "good"))
        TestTheEmployersOwnPosting.found(co, "Acme", "Analyst", self.LI, self.SEEN[0])
        self.build(co)
        TestTheEmployersOwnPosting.write(co, READY)
        self.mark(co, 2, "Applied")
        for _ in range(2):
            assert [(r["url"], r["status"]) for r in self.build(co)] == [(self.SEEN[0], READY)]

    @pytest.mark.parametrize("status", ["applied", READY])
    def test_the_employers_posting_is_not_given_again_under_another_name(self, co, capsys, status):
        rows = [(1, "Acme", "Analyst", 4.5, self.LI, "good")]
        self.rows(co, *rows)
        TestTheEmployersOwnPosting.found(co, "Acme", "Analyst", self.LI, self.SEEN[0])
        self.build(co)
        TestTheEmployersOwnPosting.write(co, status)
        self.rows(co, *rows, (2, "Acme Widgets", "Analyst", 4.4, self.SEEN[0], "good"))
        assert [r["status"] for r in self.build(co)] == ([READY] if status == READY else [])
        assert f"(row 2, 4.4/5): {self.SEEN[0]}" in capsys.readouterr().out

    def test_a_form_filled_after_a_login_comes_back(self, co):
        """The agent said `handoff` first, and the person logged in."""
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.SEEN[0], "good"))
        self.build(co)
        TestTheEmployersOwnPosting.write(co, "handoff")
        assert self.build(co) == []
        self.older(co, ("Acme", self.SEEN[0], READY))
        for _ in range(2):
            assert [r["status"] for r in self.build(co)] == [READY]

    def test_a_form_filled_at_the_employers_link_is_named_there(self, co, capsys):
        path = self.older(co, ("Acme", self.LI, READY))
        path.write_text(json.dumps(next(handoff._iter_jsonl(path)) | {
            "url": self.CHECKED[0], "found_as": "linkedin:4100000001"}) + "\n", encoding="utf-8")
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"))
        TestTheEmployersOwnPosting.found(co, "Acme", "Analyst", self.LI, self.CHECKED[0])
        for _ in range(2):
            assert self.build(co) == []
            assert f"yours to check and send: Acme - Analyst: {self.CHECKED[0]}" in capsys.readouterr().out

    def test_the_lookup_gets_further_down_the_list_each_build(self, co, monkeypatch, capsys):
        """The best roles' own postings are on sites no agent is given, day after day."""
        monkeypatch.setattr(handoff, "EMPLOYER_LOOKUPS", 2)
        asked = []

        def find(at, jobs, areas):
            asked.append([j.company for j in jobs])
            for j in jobs:
                employer_posting._save(at, j, employer_posting.Posting(
                    "confirmed", url=self.CHECKED[1] if j.company < "Co 3" else f"https://careers.acme.example/{j.company[-1]}",
                    checked=datetime.now(timezone.utc).isoformat()))
        monkeypatch.setattr(employer_posting, "find", find)
        self.rows(co, *((n, f"Co {n}", "Analyst", 5 - n / 10, self.LI + str(n), "good") for n in range(1, 5)))
        for n in range(1, 5):
            kit_files.save_jd(co, self.LI + str(n), "Analyst", "Run the reports our support team uses.")
        assert self.build(co) == []
        assert "2 more wait for the next build" in capsys.readouterr().out
        assert [r["company"] for r in self.build(co)] == ["Co 3", "Co 4"]
        assert asked == [["Co 1", "Co 2"], ["Co 3", "Co 4"]]


@pytest.mark.by_hand
class TestTheEmployersOwnPosting:
    """A role found on LinkedIn or Indeed goes to an agent at the employer's own
    posting, when that is certainly the same job, and otherwise not at all."""

    LI, IN = "https://www.linkedin.com/jobs/view/4100000001", "https://www.indeed.com/viewjob?jk=0123456789abcdef"
    AT = "https://careers.acme.example/7"

    @pytest.fixture
    def co(self, tmp_path):
        (tmp_path / "co" / "data").mkdir(parents=True)
        return tmp_path / "co"

    @staticmethod
    def rows(co, *rows, status="Evaluated"):
        """(number, company, title, score, link, what else its Notes say)"""
        (co / "data" / "applications.md").write_text(
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|---|---|---|---|---|---|---|---|\n" + "".join(
                f"| {n} | 2026-12-01 | {company} | {title} | {score}/5 | {status} | ❌ | [{n:03d}](reports/{n:03d}-x.md)"
                f" | {url} — {note} |\n" for n, company, title, score, url, note in rows), encoding="utf-8")

    @staticmethod
    def found(co, company, title, url, at, status="confirmed"):
        job = ApplyJob("1", company, title, url, 4.5)
        kit_files.save_jd(co, url, title, "Run the reports our support team uses.")
        employer_posting._save(co, job, employer_posting.Posting(
            status, url=at if status == "confirmed" else "", maybe=at, checked="2026-12-01T00:00:00+00:00"))

    @staticmethod
    def build(co, **kw):
        out = co.parent / "handoff"
        assert handoff.run(queue_path=co / "none.jsonl", out_dir=out, career_ops=co, **kw) == 0
        return [r for f in sorted(out.glob("next-roles*.jsonl")) for r in handoff._iter_jsonl(f)]

    @staticmethod
    def write(co, status):
        path = handoff.work_order_paths(co.parent / "handoff", "other")[0]
        path.write_text("".join(json.dumps(r | {"status": status}) + "\n" for r in handoff._iter_jsonl(path)),
                        encoding="utf-8")

    @staticmethod
    def ledger(co):
        return handoff.load_tracker(co.parent / "handoff" / handoff.DEFAULT_TRACKER_NAME)

    def status(self, co, num):
        rows = handoff._data.parse_applications(co / "data" / "applications.md")
        return next(r["status_canonical"] for r in rows if r["num"] == num)

    @pytest.mark.parametrize("url,found_as", [(LI, "linkedin:4100000001"), (IN, "indeed:0123456789abcdef")])
    def test_the_agent_gets_its_link_and_not_the_boards(self, co, capsys, url, found_as):
        self.rows(co, (1, "Acme", "Analyst", 4.5, url, "good"), (2, "Globex", "Clerk", 4.4, self.LI[:-1] + "2", "good"))
        self.found(co, "Acme", "Analyst", url, self.AT)
        [row] = self.build(co)
        assert (row["url"], row["found_as"], row["board"], row["status"]) == (self.AT, found_as, "other", "")
        for file in (co.parent / "handoff").glob("next-roles*"):
            assert not re.search(r"linkedin\.com|indeed\.com", file.read_text(encoding="utf-8")), file.name
        assert self.AT in handoff.work_order_paths(co.parent / "handoff", "other")[1].read_text(encoding="utf-8")
        said = capsys.readouterr().out
        assert "1 role(s) found on LinkedIn or Indeed are offered at the employer's own posting" in said
        assert "left out 1 role(s) on LinkedIn or Indeed" in said

    @pytest.mark.parametrize("status", ["unsure", "closed", "not listed", "not found"])
    def test_one_that_is_not_certain_stays_the_persons(self, co, status):
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"))
        self.found(co, "Acme", "Analyst", self.LI, self.AT, status)
        assert self.build(co) == []

    def test_one_posting_is_given_once(self, co):
        """The two boards spell its employer two ways, so the role's key can't tell."""
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"), (2, "Acme Widgets", "Analyst", 4.6, self.IN, "good"))
        self.found(co, "Acme", "Analyst", self.LI, self.AT)
        self.found(co, "Acme Widgets", "Analyst", self.IN, self.AT + "/")
        assert [r["company"] for r in self.build(co)] == ["Acme Widgets"]
        self.write(co, "applied")
        assert self.build(co) == []

    def test_not_when_it_is_a_card_of_its_own(self, co):
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"), (2, "Acme Widgets", "Analyst", 4.6, self.AT, "good"))
        tracker = co / "data" / "applications.md"
        tracker.write_text(tracker.read_text(encoding="utf-8").replace("4.6/5 | Evaluated", "4.6/5 | Applied"),
                           encoding="utf-8")
        self.found(co, "Acme", "Analyst", self.LI, self.AT)
        assert self.build(co) == []

    def test_a_filled_form_comes_back_where_it_was_filled(self, co, capsys):
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"), (2, "Acme", "Analyst", 4.1, self.IN, "good"))
        self.found(co, "Acme", "Analyst", self.LI, self.AT)
        self.build(co)
        self.write(co, READY)
        kit_files.kit_dir(co, self.LI, "Analyst").joinpath(kit_files.EMPLOYER_JSON).unlink()
        for _ in range(3):
            [row] = self.build(co)
            assert (row["url"], row["status"], row["resume_from"]) == (self.AT, READY, READY)
        [entry] = self.ledger(co)
        assert (entry.url, entry.employer_url, entry.board) == (self.LI, self.AT, "other")
        assert "already filled in" not in capsys.readouterr().out

    def test_a_form_filled_on_the_board_itself_is_not_moved(self, co, capsys):
        """The one at the employer is another form, and nobody filled it."""
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"))
        self.found(co, "Acme", "Analyst", self.LI, self.AT)
        out = co.parent / "handoff"
        out.mkdir()
        handoff.work_order_paths(out, "linkedin")[0].write_text(json.dumps(
            {"company": "Acme", "role": "Analyst", "url": self.LI, "status": READY}) + "\n", encoding="utf-8")
        assert self.build(co) == []
        assert f"already filled in, and yours to check and send: Acme - Analyst: {self.LI}" in capsys.readouterr().out

    @pytest.mark.parametrize("wrote,shown", [("applied", "Applied"), ("skip:closed", "SKIP")])
    def test_the_outcome_reaches_the_card_it_was_found_as(self, co, wrote, shown):
        """Two cards share the title, and only the posting tells them apart."""
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"), (2, "Acme", "Analyst", 4.1, self.IN, "good"))
        self.found(co, "Acme", "Analyst", self.LI, self.AT)
        assert len(self.build(co)) == 1
        self.write(co, wrote)
        assert self.build(co) == []
        assert (self.status(co, "1"), self.status(co, "2")) == (shown, "Evaluated")

    def test_a_claim_that_went_stale_is_offered_there_again(self, co):
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"))
        self.found(co, "Acme", "Analyst", self.LI, self.AT)
        self.build(co)
        self.write(co, "claimed")
        assert self.build(co) == []
        later = datetime.now(timezone.utc) + timedelta(hours=handoff.DEFAULT_CLAIM_TTL_HOURS + 1)
        assert [r["url"] for r in self.build(co, now=later)] == [self.AT]

    def asked(self, monkeypatch):
        asked = []
        monkeypatch.setattr(employer_posting, "find", lambda co, jobs, areas: asked.extend(jobs))
        return asked

    def test_the_best_an_agent_could_apply_to_are_looked_up(self, co, monkeypatch):
        monkeypatch.setattr(handoff._data, "commutable_area", lambda *a, **k: ["Dallas, TX"])
        many = [(n, f"Co {n}", "Analyst", round(3 + n / 50, 2), f"{self.LI[:-2]}{n:02d}", "good") for n in range(10, 40)]
        self.rows(co, *many, (50, "Skipped", "Analyst", 4.9, self.IN, "good — Decision: Skip"),
                  (51, "Faraway", "Analyst", 4.9, self.IN + "1", "good — Work location: On-site Chicago, IL"))
        asked = self.asked(monkeypatch)
        self.build(co)
        assert [j.company for j in asked] == [f"Co {n}" for n in range(39, 14, -1)]
        assert len({j.num for j in asked}) == handoff.EMPLOYER_LOOKUPS
        asked.clear()
        self.build(co, limit=40)
        assert len(asked) == len(many)                  # one too far away is not worth asking about

    @pytest.mark.parametrize("board", ["linkedin", "indeed", "glassdoor"])
    def test_a_build_for_another_site_looks_nothing_up(self, co, monkeypatch, board):
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"))
        asked = self.asked(monkeypatch)
        assert self.build(co, board=board) == [] and asked == []

    def test_a_failed_lookup_does_not_stop_the_build(self, co, monkeypatch, capsys):
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"), (2, "Globex", "Clerk", 4.4, self.AT, "good"))
        def broken(*a, **k):
            raise RuntimeError("no network")
        monkeypatch.setattr(employer_posting, "find", broken)
        assert [r["company"] for r in self.build(co)] == ["Globex"]
        assert "the employers could not be asked (RuntimeError: no network)" in capsys.readouterr().out

    def test_its_resume_is_the_one_in_the_roles_own_kit(self, co, monkeypatch):
        self.rows(co, (1, "Acme", "Analyst", 4.5, self.LI, "good"))
        self.found(co, "Acme", "Analyst", self.LI, self.AT)
        monkeypatch.setattr(handoff, "_make_tailor_fn", lambda *a: lambda item: kit_files.kit_key(item.url, item.role))
        assert self.build(co, tailor=True)[0]["resume_pdf"] == kit_files.kit_key(self.LI, "Analyst")

    def test_the_row_a_single_hand_off_appends_reads_back(self, tmp_path):
        prompt = handoff.role_prompt("Acme", "Analyst", self.AT, found_at=self.IN)
        assert "indeed.com" not in prompt
        path = tmp_path / "next-roles-other.jsonl"
        path.write_text(prompt.rsplit("append a JSON line: ", 1)[1], encoding="utf-8")
        [entry] = handoff.load_writeback(path)
        assert (entry.url, entry.employer_url) == (self.IN, self.AT)

    @pytest.mark.parametrize("junk", [None, 7, "", "linkedin:", "linkedin:12/../x", "indeed:a&b=c", "other:1",
                                      "https://www.linkedin.com/jobs/view/1"])
    def test_anything_else_in_found_as_is_ignored(self, junk):
        assert handoff._found_url(junk) == ""
