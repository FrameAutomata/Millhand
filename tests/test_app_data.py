"""Tests for pipeline/app/data.py — applications.md parsing + report lookup."""

import json
import re
from pathlib import Path

import pytest

from pipeline import tracker_layout
from pipeline._batch_common import ADDITION_LABEL_LINE
from pipeline.app import data
from tests.conftest import nameless


def _reset_contract_cache():
    """Drop both career-ops contract caches — they key on (path, mtime), so a
    test pointing CAREER_OPS_PATH at a fresh tmp dir must clear them to be seen."""
    tracker_layout._contract_cache.clear()
    tracker_layout._dir_cache.clear()



SAMPLE_APPLICATIONS = """# Applications Tracker

| # | Date | Company | Role | Score | Status | PDF | Report | Notes |
|---|------|---------|------|-------|--------|-----|--------|-------|
| 1 | 2026-05-27 | Acme | Backend Engineer | 4.2/5 | Evaluated | ❌ | [001](reports/001-acme-2026-05-27.md) | APPLY strong match |
| 2 | 2026-05-27 | Globex | Frontend Engineer | 2.8/5 | SKIP | ❌ | [002](reports/002-globex-2026-05-27.md) | SKIP weak fit |
| 3 | 2026-05-27 | Initech | Full Stack Engineer | 3.5/5 | Applied | ✅ | [003](reports/003-initech-2026-05-27.md) | CONSIDER ok |
"""


class TestParseApplications:
    def test_missing_file_returns_empty(self, tmp_path):
        assert data.parse_applications(tmp_path / "nope.md") == []

    def test_header_only_returns_empty(self, tmp_path):
        f = tmp_path / "applications.md"
        f.write_text(
            "# Applications Tracker\n\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n",
            encoding="utf-8",
        )
        assert data.parse_applications(f) == []

    def test_parses_rows(self, tmp_path):
        f = tmp_path / "applications.md"
        f.write_text(SAMPLE_APPLICATIONS, encoding="utf-8")
        rows = data.parse_applications(f)
        assert len(rows) == 3
        first = rows[0]
        assert first["company"] == "Acme"
        assert first["role"] == "Backend Engineer"
        assert first["status"] == "Evaluated"
        assert first["num"] == "1"

    def test_extracts_report_num_and_path(self, tmp_path):
        f = tmp_path / "applications.md"
        f.write_text(SAMPLE_APPLICATIONS, encoding="utf-8")
        rows = data.parse_applications(f)
        assert rows[0]["report_num"] == "001"
        assert rows[0]["report_path"] == "reports/001-acme-2026-05-27.md"

    def test_parses_score_value(self, tmp_path):
        f = tmp_path / "applications.md"
        f.write_text(SAMPLE_APPLICATIONS, encoding="utf-8")
        rows = data.parse_applications(f)
        assert rows[0]["score_value"] == 4.2
        assert rows[1]["score_value"] == 2.8
        assert rows[2]["score_value"] == 3.5

    def test_score_value_none_when_unparseable(self, tmp_path):
        f = tmp_path / "applications.md"
        f.write_text(
            "# Applications Tracker\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 1 | 2026-05-27 | Acme | Eng | n/a | Evaluated | ❌ | [001](reports/001-x.md) | note |\n",
            encoding="utf-8",
        )
        rows = data.parse_applications(f)
        assert rows[0]["score_value"] is None

    def test_skips_separator_and_header(self, tmp_path):
        # No data row should ever be the header or separator.
        f = tmp_path / "applications.md"
        f.write_text(SAMPLE_APPLICATIONS, encoding="utf-8")
        rows = data.parse_applications(f)
        assert all(r["num"] not in ("#", "num") for r in rows)
        assert all("---" not in r["date"] for r in rows)

    def test_row_missing_columns_skipped(self, tmp_path):
        f = tmp_path / "applications.md"
        f.write_text(
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 1 | 2026-05-27 | Acme |\n"  # too few columns
            "| 2 | 2026-05-27 | Globex | Eng | 3.0/5 | Evaluated | ❌ | [002](reports/002-x.md) | ok |\n",
            encoding="utf-8",
        )
        rows = data.parse_applications(f)
        assert len(rows) == 1
        assert rows[0]["company"] == "Globex"


class TestFindReportFile:
    def _make_reports(self, tmp_path):
        d = tmp_path / "reports"
        d.mkdir()
        (d / "001-acme-2026-05-27.md").write_text("# Acme report", encoding="utf-8")
        (d / "042-globex-2026-05-27.md").write_text("# Globex report", encoding="utf-8")
        return d

    def test_finds_by_padded_number(self, tmp_path):
        d = self._make_reports(tmp_path)
        f = data.find_report_file(d, "001")
        assert f is not None and f.name == "001-acme-2026-05-27.md"

    def test_finds_with_padding_mismatch(self, tmp_path):
        # Tracker may store "42" while the file is "042-...".
        d = self._make_reports(tmp_path)
        f = data.find_report_file(d, "42")
        assert f is not None and f.name == "042-globex-2026-05-27.md"

    def test_missing_number_returns_none(self, tmp_path):
        d = self._make_reports(tmp_path)
        assert data.find_report_file(d, "999") is None

    def test_non_numeric_returns_none(self, tmp_path):
        d = self._make_reports(tmp_path)
        assert data.find_report_file(d, "abc") is None

    def test_missing_dir_returns_none(self, tmp_path):
        assert data.find_report_file(tmp_path / "nope", "001") is None

    def test_reserved_lock_never_shadows_a_real_report(self, tmp_path):
        """A lock sorts before the real report, so a first-match glob returned
        it and the pane rendered JSON. See find_report_file's comment."""
        d = self._make_reports(tmp_path)
        (d / "003-RESERVED.md").write_text(
            '{"pid":405455,"token":"109541c8","created_at":"2026-08-27T03:10:07Z"}',
            encoding="utf-8",
        )
        (d / "003-tenet-healthcare-2026-08-26.md").write_text("# Tenet", encoding="utf-8")

        f = data.find_report_file(d, "003")
        assert f is not None and f.name == "003-tenet-healthcare-2026-08-26.md"

    def test_reserved_lock_alone_is_not_a_report(self, tmp_path):
        """A number with only a lock has no report yet — that is None, not a
        file full of JSON."""
        d = self._make_reports(tmp_path)
        (d / "007-RESERVED.md").write_text('{"pid":1,"token":"x"}', encoding="utf-8")
        assert data.find_report_file(d, "007") is None

    def test_sorted_tie_break_is_stable(self, tmp_path):
        """Two REAL reports can share a number (`_rename_report_file`: "a number
        matches two files"). Nothing here knows which the row meant, so pin the
        tie-break — otherwise the sort has no guard and a later tidy could drop
        it, silently making the pane's choice vary between requests."""
        d = self._make_reports(tmp_path)
        (d / "055-alpha-2026-01-01.md").write_text("# A", encoding="utf-8")
        (d / "055-zulu-2026-01-01.md").write_text("# Z", encoding="utf-8")
        assert data.find_report_file(d, "055").name == "055-alpha-2026-01-01.md"
        assert data.find_report_file(d, "055").name == "055-alpha-2026-01-01.md"


class TestReportNumbersCountLocks:
    """The MIRROR of find_report_file's rule, and the reason it is dangerous to
    "make them consistent": these ask whether a number is TAKEN, and a lock
    takes it. Guarding it here so a future tidy that propagates the skip fails
    loudly instead of handing out a reserved number."""

    def test_report_numbers_counts_a_reserved_lock(self, tmp_path):
        d = tmp_path / "reports"
        d.mkdir()
        (d / "009-RESERVED.md").write_text('{"pid":1}', encoding="utf-8")
        assert "009" in {n.lstrip("0").zfill(3) for n in data._report_numbers(d)} or \
               9 in {int(n) for n in data._report_numbers(d)}


SAMPLE_TSV = (
    "2920\t2026-05-27\tTential Solutions\tFullstack Developer\tEvaluada\t4.0/5\tnull\t"
    "[2920](reports/2920-tential-solutions-2026-05-27.md)\tCONSIDER: strong match\n"
)


class TestParseTrackerAdditions:
    def _make(self, tmp_path, files: dict[str, str]) -> Path:
        d = tmp_path / "batch" / "tracker-additions"
        d.mkdir(parents=True)
        for name, content in files.items():
            (d / name).write_text(content, encoding="utf-8")
        return d

    def test_missing_dir_returns_empty(self, tmp_path):
        assert data.parse_tracker_additions(tmp_path / "nope") == []

    def test_tags_easy_apply_from_sibling_data_dir(self, tmp_path):
        # Fallback rows must carry easy_apply too, so the apply button gating
        # works when the UI shows unmerged tracker-additions.
        tsv = (
            "1\t2026-05-27\tAcme\tEng\tEvaluated\t4.0/5\tnull\t[1](reports/1.md)\t"
            "APPLY https://www.indeed.com/viewjob?jk=aaa\n"
            "2\t2026-05-27\tGlobex\tEng\tEvaluated\t3.0/5\tnull\t[2](reports/2.md)\t"
            "APPLY https://www.indeed.com/viewjob?jk=bbb\n"
        )
        d = self._make(tmp_path, {"x.tsv": tsv})
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "easy-apply-urls.txt").write_text(
            "https://www.indeed.com/viewjob?jk=aaa\n", encoding="utf-8"
        )
        by_co = {r["company"]: r for r in data.parse_tracker_additions(d)}
        assert by_co["Acme"]["easy_apply"] is True
        assert by_co["Globex"]["easy_apply"] is False

    def test_parses_tsv_row(self, tmp_path):
        d = self._make(tmp_path, {"562.tsv": SAMPLE_TSV})
        rows = data.parse_tracker_additions(d)
        assert len(rows) == 1
        r = rows[0]
        assert r["num"] == "2920"
        assert r["company"] == "Tential Solutions"
        assert r["role"] == "Fullstack Developer"
        assert r["status"] == "Evaluada"      # status before score in TSV order
        assert r["score_value"] == 4.0
        assert r["report_num"] == "2920"
        assert r["report_path"] == "reports/2920-tential-solutions-2026-05-27.md"
        assert "CONSIDER" in r["notes"]

    def test_sorted_by_tracker_number(self, tmp_path):
        d = self._make(tmp_path, {
            "a.tsv": SAMPLE_TSV.replace("2920", "30"),
            "b.tsv": SAMPLE_TSV.replace("2920", "5"),
            "c.tsv": SAMPLE_TSV.replace("2920", "100"),
        })
        rows = data.parse_tracker_additions(d)
        assert [r["num"] for r in rows] == ["5", "30", "100"]

    def test_notes_with_tab_not_oversplit(self, tmp_path):
        # A stray tab in notes must not break column alignment (maxsplit guard).
        tsv = SAMPLE_TSV.rstrip("\n").rsplit("\t", 1)[0] + "\tnote\twith\ttabs\n"
        d = self._make(tmp_path, {"x.tsv": tsv})
        rows = data.parse_tracker_additions(d)
        assert len(rows) == 1
        assert rows[0]["notes"] == "note\twith\ttabs"

    def test_short_row_skipped(self, tmp_path):
        d = self._make(tmp_path, {"bad.tsv": "1\t2026-05-27\tAcme\n"})
        assert data.parse_tracker_additions(d) == []

    # The worker's label row since career-ops#3706 (tests/conftest.py). Legacy
    # headerless files still arrive too, and the tests above keep their reading.
    LABELS = ADDITION_LABEL_LINE + "\n"

    def test_headed_file_yields_its_one_data_row(self, tmp_path):
        """The board reads unmerged additions when the merge did not run. Split
        line by line, a headed file's label row is a ten-cell line like any
        other, and the board listed a role called "role" at "company" beside
        the real one."""
        d = self._make(tmp_path, {
            "562.tsv": self.LABELS + SAMPLE_TSV.rstrip("\n") + "\thttps://x/j/562\n"})
        rows = data.parse_tracker_additions(d)
        assert len(rows) == 1
        r = rows[0]
        assert (r["num"], r["company"], r["role"]) == ("2920", "Tential Solutions", "Fullstack Developer")
        assert r["status"] == "Evaluada" and r["score_value"] == 4.0
        assert r["report_num"] == "2920"

    def test_the_url_column_rides_into_notes_once(self, tmp_path, alias_table):
        """A headed row carries its posting URL in a `url` column of its own,
        while every reader of these dicts — `extract_url`, the board's "Open
        posting" — looks for it in Notes. So it is composed in, in front as the
        merge-time sanitizer puts it, and a row whose Notes already carry a URL
        does not get a second. The baked table is pinned so the test reads the
        same labels with or without a local ./career-ops."""
        alias_table()
        url = "https://www.indeed.com/viewjob?jk=abc"
        bare = SAMPLE_TSV.rstrip("\n") + f"\t{url}\n"
        noted = (bare.replace("CONSIDER: strong match", f"CONSIDER: strong match — {url}")
                 .replace("2920", "2921"))
        d = self._make(tmp_path, {"a.tsv": self.LABELS + bare, "b.tsv": self.LABELS + noted})
        rows = {r["num"]: r for r in data.parse_tracker_additions(d)}
        assert rows["2920"]["notes"] == f"{url} — CONSIDER: strong match"
        assert data.extract_url(rows["2920"]["notes"]) == url
        assert rows["2921"]["notes"].count(url) == 1

    def test_headed_file_without_a_data_row_yields_nothing(self, tmp_path):
        # A label line alone is "headed, nothing to read" — not a role called
        # "role", which is what falling through to the positional read lists.
        d = self._make(tmp_path, {"x.tsv": self.LABELS})
        assert data.parse_tracker_additions(d) == []


class TestLoadJobs:
    def _career_ops(self, tmp_path) -> Path:
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "batch" / "tracker-additions").mkdir(parents=True)
        return co

    def test_prefers_applications_md(self, tmp_path):
        co = self._career_ops(tmp_path)
        (co / "data" / "applications.md").write_text(SAMPLE_APPLICATIONS, encoding="utf-8")
        (co / "batch" / "tracker-additions" / "x.tsv").write_text(SAMPLE_TSV, encoding="utf-8")
        result = data.load_jobs(co)
        assert result["source"] == "applications"
        assert len(result["rows"]) == 3  # from applications.md, not the tsv

    def test_falls_back_to_tracker_additions(self, tmp_path):
        # No applications.md → use raw tracker-additions. This is exactly the
        # production case where merge-tracker didn't run.
        co = self._career_ops(tmp_path)
        (co / "batch" / "tracker-additions" / "562.tsv").write_text(SAMPLE_TSV, encoding="utf-8")
        result = data.load_jobs(co)
        assert result["source"] == "tracker-additions"
        assert len(result["rows"]) == 1
        assert result["rows"][0]["company"] == "Tential Solutions"

    def test_empty_applications_md_falls_back(self, tmp_path):
        co = self._career_ops(tmp_path)
        (co / "data" / "applications.md").write_text(
            "# Applications Tracker\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n",
            encoding="utf-8",
        )
        (co / "batch" / "tracker-additions" / "562.tsv").write_text(SAMPLE_TSV, encoding="utf-8")
        result = data.load_jobs(co)
        assert result["source"] == "tracker-additions"

    def test_nothing_anywhere(self, tmp_path):
        co = self._career_ops(tmp_path)
        result = data.load_jobs(co)
        assert result == {"rows": [], "source": "none"}


class TestCanonicalStatus:
    def test_canonical_passthrough(self):
        assert data.canonical_status("Applied") == "Applied"
        assert data.canonical_status("evaluated") == "Evaluated"

    def test_spanish_aliases(self):
        assert data.canonical_status("Evaluada") == "Evaluated"
        assert data.canonical_status("Aplicada") == "Applied"
        assert data.canonical_status("Rechazado") == "Rejected"
        assert data.canonical_status("Descartada") == "Discarded"

    def test_strips_markdown_bold(self):
        assert data.canonical_status("**Applied**") == "Applied"

    def test_unknown_passes_through(self):
        assert data.canonical_status("Negotiating") == "Negotiating"

    def test_status_canonical_field_on_rows(self, tmp_path):
        f = tmp_path / "applications.md"
        f.write_text(
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 1 | 2026-05-27 | Acme | Eng | 4.0/5 | Evaluada | ❌ | [001](reports/001-x.md) | n |\n",
            encoding="utf-8",
        )
        rows = data.parse_applications(f)
        assert rows[0]["status"] == "Evaluada"
        assert rows[0]["status_canonical"] == "Evaluated"


def _row_cells(text, num):
    """The stripped cells of tracker row `num` at the LINE level (edge cells
    included), or None — how the row editor's tests read what it wrote."""
    for line in text.splitlines():
        if line.lstrip().startswith(f"| {num} "):
            return [c.strip() for c in line.split("|")]
    return None


class TestSetStatusInText:
    APPS = (
        "# Applications Tracker\n\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 1 | 2026-05-27 | Acme | Eng | 4.0/5 | Evaluated | ❌ | [001](reports/001-x.md) | apply now |\n"
        "| 2 | 2026-05-27 | Globex | Dev | 3.0/5 | Evaluated | ❌ | [002](reports/002-y.md) | maybe |\n"
    )

    @staticmethod
    def _status_of(text, num):
        cells = _row_cells(text, num)
        return cells[6] if cells else None

    def test_changes_only_target_status(self):
        out = data.set_status_in_text(self.APPS, "2", "Applied")
        assert self._status_of(out, "2") == "Applied"
        assert self._status_of(out, "1") == "Evaluated"

    def test_preserves_other_cells_verbatim(self):
        out = data.set_status_in_text(self.APPS, "1", "Interview")
        assert "[001](reports/001-x.md)" in out
        assert "apply now" in out
        assert self._status_of(out, "1") == "Interview"

    def test_unknown_num_unchanged(self):
        assert data.set_status_in_text(self.APPS, "999", "Applied") == self.APPS

    def test_header_not_editable(self):
        # Passing "#" must not rewrite the header row's Status cell.
        assert data.set_status_in_text(self.APPS, "#", "Applied") == self.APPS


class TestRecordStatusOverride:
    """The shared pending-status channel (kanban drags + apply auto-submits)."""

    def test_creates_and_merges(self, tmp_path):
        import json
        p = tmp_path / "overrides.json"
        data.record_status_override("7", "Applied", p)
        data.record_status_override("9", "Rejected", p)
        assert json.loads(p.read_text(encoding="utf-8")) == {"7": "Applied", "9": "Rejected"}

    def test_overwrites_same_num(self, tmp_path):
        import json
        p = tmp_path / "overrides.json"
        data.record_status_override("7", "Evaluated", p)
        data.record_status_override("7", "Applied", p)
        assert json.loads(p.read_text(encoding="utf-8")) == {"7": "Applied"}

    def test_corrupt_file_tolerated(self, tmp_path):
        import json
        p = tmp_path / "overrides.json"
        p.write_text("not json{", encoding="utf-8")
        data.record_status_override("7", "Applied", p)
        assert json.loads(p.read_text(encoding="utf-8")) == {"7": "Applied"}

    def test_non_dict_top_level_tolerated(self, tmp_path):
        # A JSON array (or any non-object) must not poison index access — the
        # torn-read-wipe path the consolidation guards against.
        import json
        p = tmp_path / "overrides.json"
        p.write_text("[1, 2, 3]", encoding="utf-8")
        assert data.load_status_overrides(p) == {}
        data.record_status_override("7", "Applied", p)
        assert json.loads(p.read_text(encoding="utf-8")) == {"7": "Applied"}

    def test_identity_anchored_value(self, tmp_path):
        import json
        p = tmp_path / "overrides.json"
        data.record_status_override("7", "Applied", p, company="Acme", role="Eng")
        v = json.loads(p.read_text(encoding="utf-8"))["7"]
        assert v == {"status": "Applied", "company": "Acme", "role": "Eng"}
        assert data.override_status(v) == "Applied"
        assert data.override_identity(v) == ("Acme", "Eng")

    def test_plain_value_has_no_identity(self):
        assert data.override_status("Applied") == "Applied"
        assert data.override_identity("Applied") is None

    def test_a_by_hand_note_only_when_the_newest_mark_is_the_rechecks(self):
        closed = "https://x — APPLY — Closed 2026-09-06 (liveness re-check: HTTP 404)"
        assert data.by_hand_note_for(closed, "Discarded", "2026-09-08") == "Set Discarded 2026-09-08 (by hand)"
        assert data.by_hand_note_for("https://x — APPLY", "Discarded", "2026-09-08") == ""
        reopened = closed + " — Reopened 2026-09-07 (re-posted and re-evaluated)"
        assert data.by_hand_note_for(reopened, "Discarded", "2026-09-08") == ""

    def test_record_status_override_carries_a_note(self, tmp_path):
        import json
        p = tmp_path / "overrides.json"
        data.record_status_override("7", "Discarded", p, note="Set Discarded 2026-09-08 (by hand)")
        v = json.loads(p.read_text(encoding="utf-8"))["7"]
        assert data.override_note(v) == "Set Discarded 2026-09-08 (by hand)"
        assert data.override_identity(v) is None                   # still keyed by num

    def test_a_note_rides_in_the_override(self):
        """The re-check's Closed mark and the merge's Reopened mark must reach
        the cloud with the status (#163): a status-only Push made the cloud read
        a re-check Discard as a person's, and Refresh then erased the mark here."""
        mark = "Closed 2026-09-06 (liveness re-check: HTTP 404)"
        v = data._override_value("Discarded", "Acme", "Eng", mark)
        assert v == {"status": "Discarded", "company": "Acme", "role": "Eng", "note": mark}
        assert data.override_note(v) == mark and data.override_note("Applied") == ""
        assert "note" not in data._override_value("Applied", "Acme", "Eng")
        # No identity anchor: still a record, keyed by num like a plain one.
        v = data._override_value("Evaluated", None, None, "Reopened 2026-09-08 (re-posted and re-evaluated)")
        assert data.override_identity(v) is None and data.override_status(v) == "Evaluated"

    def test_record_status_changes_carries_the_note_into_the_override(self, tmp_path):
        apps = tmp_path / "applications.md"
        apps.write_text(TestPushPayload.APPS, encoding="utf-8")
        mark = "Closed 2026-09-06 (liveness re-check: HTTP 404)"
        data.record_status_changes(apps, [("3", "Discarded", "Acme", "Engineer")], notes={"3": mark})
        assert data.load_status_overrides()["3"] == {
            "status": "Discarded", "company": "Acme", "role": "Engineer", "note": mark}

    def test_clear_only_named_keys(self, tmp_path):
        # Selective clear keeps an entry written between a push's snapshot and now.
        import json
        p = tmp_path / "overrides.json"
        data.record_status_override("1", "Applied", p)
        data.record_status_override("2", "Rejected", p)
        data.clear_status_overrides({"1": "Applied"}, p)
        assert json.loads(p.read_text(encoding="utf-8")) == {"2": "Rejected"}

    def test_clear_keeps_a_key_rewritten_since_the_snapshot(self, tmp_path):
        # A card dragged again while the push was in flight: the cloud got the
        # old value, so the new one must stay pending for the next push.
        import json
        p = tmp_path / "overrides.json"
        data.record_status_override("1", "Applied", p, company="Acme", role="Engineer")
        pushed = data.load_status_overrides(p)
        data.record_status_override("1", "Rejected", p, company="Acme", role="Engineer")
        data.clear_status_overrides(pushed, p)
        assert data.override_status(json.loads(p.read_text(encoding="utf-8"))["1"]) == "Rejected"


class TestOverrideFileLock:
    """The override file has writers in more than one process — the UI, a local
    run's orchestrate subprocess, a Push from outside the UI — and the thread
    lock serializes only threads, so each read/modify/write also takes a pid
    lock file beside it."""

    # Takes the lock, signals, then does its own whole-file write after a delay
    # and releases. A writer that did not wait would read before that write and
    # lose it.
    HOLDER = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "from pipeline._batch_common import (acquire_process_lock,\n"
        "                                    atomic_write_text, release_process_lock)\n"
        "p = Path(sys.argv[1]); lock = p.with_name(p.name + '.lock')\n"
        "assert acquire_process_lock(lock, max_age=60)\n"
        "print('held')\n"
        "time.sleep(0.5)\n"
        "atomic_write_text(p, json.dumps({'other': 'Applied'}))\n"
        "release_process_lock(lock)\n"
    )

    def test_a_write_waits_for_another_process_and_keeps_its_edit(self, tmp_path):
        import json
        import subprocess
        import sys
        p = tmp_path / "overrides.json"
        root = Path(__file__).resolve().parent.parent
        holder = subprocess.Popen([sys.executable, "-u", "-c", self.HOLDER, str(p)],
                                  cwd=root, stdout=subprocess.PIPE, text=True)
        try:
            assert holder.stdout.readline().strip() == "held"
            data.record_status_override("7", "Applied", p)
            assert holder.wait(timeout=30) == 0
        finally:
            holder.kill()
            holder.stdout.close()
        assert json.loads(p.read_text(encoding="utf-8")) == {"other": "Applied", "7": "Applied"}
        assert not data.override_lock_path(p).exists()

    def test_a_lock_it_cannot_get_is_written_through_with_a_warning(self, tmp_path,
                                                                    monkeypatch, capsys):
        """Every caller is best-effort, and the unlocked write is the behaviour
        before the lock existed; refusing would drop a person's drag."""
        import json
        import subprocess
        import sys
        import time
        p = tmp_path / "overrides.json"
        lock = data.override_lock_path(p)
        monkeypatch.setattr(data, "_OVERRIDE_LOCK_WAIT", 0.1)
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            lock.write_text(f"{live.pid} {time.time()}", encoding="utf-8")
            data.record_status_override("7", "Applied", p)
        finally:
            live.kill()
            live.wait()
        assert json.loads(p.read_text(encoding="utf-8")) == {"7": "Applied"}
        assert "still held by another process" in capsys.readouterr().out
        assert lock.read_text(encoding="utf-8").startswith(f"{live.pid} ")   # not ours to delete

    def test_a_lock_that_raises_is_a_miss_not_a_lost_edit(self, tmp_path, monkeypatch, capsys):
        # A Windows sharing violation on a lock file mid-delete raises out of
        # os.open; record_status_override would swallow it with the edit.
        import json

        def raising(*a, **k):
            raise PermissionError(32, "sharing violation")
        monkeypatch.setattr(data, "acquire_process_lock", raising)
        monkeypatch.setattr(data, "_OVERRIDE_LOCK_WAIT", 0.05)
        p = tmp_path / "overrides.json"
        data.record_status_override("7", "Applied", p)
        assert json.loads(p.read_text(encoding="utf-8")) == {"7": "Applied"}
        assert "without it" in capsys.readouterr().out


class TestOverrideMatchesRow:
    def test_identity_matches_by_company_and_role(self):
        row = {"company": "Acme Inc.", "role": "Senior Engineer", "num": "9"}
        v = {"status": "Applied", "company": "acme inc", "role": "senior engineer"}
        assert data.override_matches_row(v, row) is True

    def test_company_only_anchor_matches_any_role(self):
        row = {"company": "Acme", "role": "Whatever", "num": "9"}
        assert data.override_matches_row({"status": "Applied", "company": "Acme", "role": ""}, row) is True

    def test_wrong_company_does_not_match(self):
        row = {"company": "Globex", "role": "Eng", "num": "9"}
        assert data.override_matches_row({"status": "Applied", "company": "Acme", "role": "Eng"}, row) is False

    def test_plain_value_never_matches(self):
        assert data.override_matches_row("Applied", {"company": "Acme", "role": "Eng"}) is False


def _num_by_identity(md, company, role):
    """The num of the ONE row a company (+ role) names — `row_locator`'s
    identity half, which Push places every override with — or None."""
    row = data.row_locator(data.parse_applications_text(md))(
        None, {"status": "", "company": company, "role": role})
    return row and row["num"]


class TestIdentityLookup:
    APPS = (
        "# Applications Tracker\n\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 11 | 2026-06-01 | Acme | Eng | 4.0/5 | Evaluated | ❌ | [011](reports/011.md) | x |\n"
        "| 12 | 2026-06-01 | Globex | Dev | 4.5/5 | Evaluated | ❌ | [012](reports/012.md) | y |\n"
    )

    def test_resolves_to_correct_num(self):
        assert _num_by_identity(self.APPS, "Globex", "Dev") == "12"

    def test_company_only(self):
        assert _num_by_identity(self.APPS, "Acme", "") == "11"

    def test_no_match_returns_none(self):
        assert _num_by_identity(self.APPS, "Initech", "QA") is None

    def test_two_rows_sharing_it_are_no_answer(self):
        """Two reqs with one title: the first is a guess, and a wrong one marks
        the application the person did not touch."""
        two = self.APPS + ("| 13 | 2026-06-01 | Globex | Dev | 4.5/5 | Evaluated | ❌ "
                           "| [013](reports/013.md) | z |\n")
        assert _num_by_identity(two, "Globex", "Dev") is None


class TestPushPayload:
    """#1: building the push payload. An identity-anchored override that DOESN'T
    resolve in the tracker must NOT fall back to its (foreign) num and mark
    a different company — and must be reported unresolved so the caller doesn't
    clear it (losing the real pending Applied forever)."""

    # num 5 is Globex here — an Acme identity override keyed by '5' must not
    # touch this row.
    APPS = (
        "# Applications Tracker\n\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 3 | 2026-06-01 | Acme | Engineer | 4.2/5 | Evaluated | ❌ | [003](reports/003.md) | a |\n"
        "| 5 | 2026-06-01 | Globex | Dev | 4.5/5 | Evaluated | ❌ | [005](reports/005.md) | b |\n"
    )

    def _plan(self, overrides, apps=None):
        return data.plan_push(apps or self.APPS, apps or self.APPS, overrides)

    def test_unresolved_identity_is_not_dispatched(self):
        base_no_acme = (
            "# Applications Tracker\n\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
            "| 5 | 2026-06-01 | Globex | Dev | 4.5/5 | Evaluated | ❌ | [005](reports/005.md) | b |\n"
        )
        plan = self._plan({"5": {"status": "Applied", "company": "Acme", "role": "Engineer"}},
                          base_no_acme)
        assert plan["payload"] == {}          # nothing dispatched to the cloud
        assert plan["unresolved"] == ["5"]    # flagged so the caller won't clear it
        assert plan["local"] == []            # and Globex (num 5) is not written either

    def test_resolved_identity_targets_the_correct_row(self):
        plan = self._plan({"99": {"status": "Applied", "company": "Acme", "role": "Engineer"}})
        assert nameless(plan["payload"]) == {"3": "Applied"}     # resolved to Acme's real num
        assert plan["dispatched"] == ["99"] and plan["unresolved"] == []

    def test_plain_override_by_num(self):
        assert nameless(self._plan({"5": "SKIP"})["payload"]) == {"5": "SKIP"}

    def test_a_noted_override_is_dispatched_with_its_note(self):
        mark = "Closed 2026-09-06 (liveness re-check: HTTP 404)"
        plan = self._plan({"99": {"status": "Discarded", "company": "Acme", "role": "Engineer",
                                  "note": mark}})
        assert nameless(plan["payload"]) == {"3": {"status": "Discarded", "note": mark}}
        text, applied = data.apply_cloud_overrides(self.APPS, plan["payload"])
        row = {r["num"]: r for r in data.parse_applications_text(text)}["3"]
        assert applied == 1
        assert row["status_canonical"] == "Discarded" and row["notes"] == f"a — {mark}"

    def test_apply_cloud_overrides_reads_both_payload_shapes(self):
        """What edit-tracker.yml runs: the plain {num: status} a kanban drag
        sends, and the {num: {status, note}} a re-check Discard sends."""
        mark = "Reopened 2026-09-08 (re-posted and re-evaluated)"
        text, applied = data.apply_cloud_overrides(
            self.APPS, {"3": "Applied", "5": {"status": "Evaluated", "note": mark}, "9": "SKIP"})
        assert applied == 2                                     # there is no row 9
        rows = {r["num"]: r for r in data.parse_applications_text(text)}
        assert rows["3"]["status_canonical"] == "Applied" and rows["3"]["notes"] == "a"
        assert rows["5"]["status_canonical"] == "Evaluated" and rows["5"]["notes"] == f"b — {mark}"
        # A dispatch applied twice (a cancelled, re-run workflow) does not stack the mark.
        again, applied = data.apply_cloud_overrides(text, {"5": {"status": "Evaluated", "note": mark}})
        assert again == text and applied == 0


class TestTheCloudChecksWhoseRowItIs:
    """A Push is applied by row number, possibly after the cloud's tracker was
    replaced or its numbering restarted (#303)."""

    APPS = TestPushPayload.APPS
    RENUMBERED = APPS.replace("| 3 |", "| 9 |").replace("| 5 |", "| 3 |")      # 3 is Globex now

    def test_each_entry_says_whose_row_it_is_for(self):
        mark = "Closed 2026-09-06 (liveness re-check: HTTP 404)"
        sent = data.plan_push(self.APPS, self.APPS, {
            "3": "Applied", "5": {"status": "Discarded", "company": "Globex", "role": "Dev", "note": mark}})
        assert sent["payload"] == {
            "3": {"status": "Applied", "company": "Acme", "role": "Engineer"},
            "5": {"status": "Discarded", "note": mark, "company": "Globex", "role": "Dev"}}
        assert sent["pushed"] == {"3": "Applied", "5": {"status": "Discarded", "note": mark}}
        text, applied = data.apply_cloud_overrides(self.APPS, sent["payload"])
        assert applied == 2 and "company" not in text

    def test_a_number_that_is_another_role_now_is_left_alone(self, capsys):
        payload = data.plan_push(self.APPS, self.APPS, {"3": "Applied"})["payload"]
        assert data.apply_cloud_overrides(self.RENUMBERED, payload) == (self.RENUMBERED, 0)
        said = capsys.readouterr().out
        assert "#3" in said and "Acme" not in said and "Globex" not in said      # the log is on GitHub

    def test_the_same_name_written_another_way_is_the_same_role(self):
        payload = {"3": {"status": "Applied", "company": "ACME ", "role": "engineer"}}
        assert data.apply_cloud_overrides(self.APPS, payload)[1] == 1

    def test_one_typed_into_the_workflow_by_hand_needs_no_name(self):
        assert data.apply_cloud_overrides(self.RENUMBERED, {"3": "Applied"})[1] == 1

    def test_and_the_board_takes_such_a_change_back(self):
        """Left out there, it is waiting here again once this board sees the new numbering."""
        ((key, row, value),) = data.pushed_off_their_row(
            {"3": "Applied"}, data.parse_applications_text(self.APPS),
            data.parse_applications_text(self.RENUMBERED))
        assert key == "3" and row["company"] == "Acme" and data.override_status(value) == "Applied"

    def test_the_names_count_towards_what_one_push_can_carry(self):
        rows = [(n, "C" * 150 + str(n), "R" * 150, "Evaluated") for n in range(1, 400)]
        plan = data.plan_push(_apps(*rows), _apps(*rows), {str(n): "Applied" for n, *_ in rows})
        assert plan["later"] and len(plan["payload"]) + len(plan["later"]) == len(rows)
        assert len(json.dumps({"inputs": {"status_overrides_json": json.dumps(plan["payload"])}})) < 65_535


def _apps(*rows):
    """A tracker from (num, company, role, status[, notes]) rows."""
    head = ("# Applications Tracker\n\n"
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n")
    return head + "".join(
        f"| {n} | 2026-12-01 | {c} | {r} | 4.0/5 | {s} | ❌ | [{n:03d}](reports/{n:03d}.md) "
        f"| {notes[0] if notes else 'x'} |\n" for n, c, r, s, *notes in rows)


def _ident(status, company, role, **extra):
    return {"status": status, "company": company, "role": role, **extra}


class TestRowLocator:
    """Which row an override targets. Its key is the number it was recorded
    against — a slot a Refresh can hand to another row — so it is placed by
    its identity and the posting URL its row had, and by the key only where
    no URL is on record."""

    @property
    def ROWS(self):
        return data.parse_applications_text(_apps(
            (1, "Acme", "Eng", "Evaluated"), (2, "Acme", "Eng", "Evaluated"),
            (3, "Gamma", "New", "Evaluated"), (4, "Beta", "Analyst", "Evaluated")))

    def _num(self, key, value):
        row = data.row_locator(self.ROWS)(key, value)
        return row and row["num"]

    def test_the_row_at_the_key_when_it_is_the_one(self):
        assert self._num("4", _ident("Applied", "Beta", "Analyst")) == "4"

    def test_a_renumbered_row_is_found_by_its_identity(self):
        # Recorded as #3 before a Refresh gave #3 to Gamma.
        assert self._num("3", _ident("Applied", "Beta", "Analyst")) == "4"

    def test_with_no_url_two_reqs_sharing_a_title_are_told_apart_by_the_key(self):
        assert self._num("2", _ident("Applied", "Acme", "Eng")) == "2"

    def test_a_shared_title_away_from_its_key_is_no_guess(self):
        assert self._num("3", _ident("Applied", "Acme", "Eng")) is None

    def test_an_identity_no_row_has(self):
        assert self._num("4", _ident("Applied", "Initech", "QA")) is None

    def test_a_bare_status_means_the_row_at_its_key(self):
        assert self._num("3", "Applied") == "3"
        assert self._num("9", "Applied") is None

    def test_target_row_checks_what_the_board_showed(self):
        assert data.target_row(self.ROWS, "3", "Beta", "Analyst")["num"] == "4"
        assert data.target_row(self.ROWS, "3")["num"] == "3"            # an older client
        assert data.target_row(self.ROWS, "1", "Initech", "QA") is None


    def test_a_blank_company_is_an_identity_too(self):
        """A Company cell left blank (a pre-#6062 headerless merge, a hand
        edit): override_matches_row matches "" to "", so the locator must too,
        or every drag on the row is refused as a stale tab."""
        rows = data.parse_applications_text(_apps(
            (1, "Acme", "Eng", "Evaluated"), (2, "", "Analyst", "Evaluated", "https://x/b")))
        assert data.target_row(rows, "2", "", "Analyst", "https://x/b")["num"] == "2"
        assert data.row_locator(rows)("7", _ident("Applied", "", "Analyst"))["num"] == "2"
        assert data.target_row(rows, "2", "", "Engineer", "https://x/b") is None

    def test_a_name_with_no_latin_letter_is_an_identity_of_its_own(self):
        """normalize_company keeps ASCII letters and digits only, so every
        fully non-Latin row keyed as ("", ""), which the locator refused:
        nothing could be set on it from the board. identity_key keys such a
        name in its own script, and a Latin name as before."""
        rows = data.parse_applications_text(_apps(
            (1, "Acme", "Eng", "Evaluated"),
            (5, "株式会社テスト", "データアナリスト", "Evaluated", "https://x/5"),
            (6, "Яндекс", "Аналитик", "Evaluated", "https://x/6"),
            (7, "Sony", "ソフトウェアエンジニア", "Evaluated", "https://x/7"),
            (8, "Sony", "Designer", "Evaluated", "https://x/8")))
        assert data.target_row(rows, "5", "株式会社テスト", "データアナリスト", "https://x/5")["num"] == "5"
        assert data.target_row(rows, "6", "ЯНДЕКС", "аналитик")["num"] == "6"      # case-folded
        assert data.target_row(rows, "5", "Яндекс", "Аналитик", "https://x/5")["num"] == "6"
        # A Latin company with a non-Latin title was a company-only anchor,
        # matching any Sony row; now the title is part of it.
        assert data.row_locator(rows)("9", _ident("Applied", "Sony", "ソフトウェアエンジニア"))["num"] == "7"
        assert not data._same_row(rows[1], rows[2])
        assert data._row_identity(rows[0]) == "acme::eng"
        assert data.identity_key("Acme, Inc.") == "acmeinc"
        assert data.identity_key("株式会社 テスト!") == "株式会社テスト"
        assert data.identity_key("—") == "" and data.identity_key(None) == ""


    def test_a_name_with_non_latin_letters_is_keyed_in_full(self):
        """Its ASCII residue alone made unrelated rows one identity: "SK하이닉스"
        and "SK텔레콤" were both "sk". A Latin name keys as it always has."""
        rows = data.parse_applications_text(_apps(
            (1, "SK하이닉스", "Data Analyst", "Evaluated", "https://x/1"),
            (2, "SK텔레콤", "Data Analyst", "Evaluated", "https://x/2"),
            (3, "Nestlé", "Engineer", "Evaluated", "https://x/3")))
        assert not data._same_row(rows[0], rows[1])
        assert data.target_row(rows, "1", "SK텔레콤", "Data Analyst")["num"] == "2"
        hynix, telecom = (_ident("Applied", c, "Data Analyst") for c in ("SK하이닉스", "SK텔레콤"))
        assert data.override_matches_row(hynix, rows[0]) and not data.override_matches_row(telecom, rows[0])
        assert not data._same_identity(hynix, telecom) and not data._same_target(hynix, telecom)
        assert data._row_identity(rows[2]) == "nestl::engineer"
        assert data.identity_key("ＮＴＴ") == data.identity_key("NTT") == "ntt"
        assert data.identity_key("ＮＴＴデータ") == data.identity_key("NTTデータ") == "nttデータ"
        # Latin-script letters Unicode does not name LATIN, and a name with no
        # letter or number at all, key as they did.
        assert data.identity_key("µTorrent") == "torrent"
        assert data.identity_key("🚀\ufe0f") == "" and data.identity_key("—") == ""
        # The full key leaves out what is no part of a name, and folds case
        # whole: a variation selector, ™, a final sigma.
        assert data.identity_key("テスト\ufe0f") == data.identity_key("テスト")
        assert data.identity_key("ソニー™") == data.identity_key("ソニー")
        assert data.identity_key("ΑΣ") == data.identity_key("ασ")


class TestRowLocatorPostingUrl:
    """Two reqs sharing a company::role, both only on this board: a Refresh
    that gives the cloud as many new rows as lie between them hands the second
    one's old number to the first, so the key would put a status set on one req
    on the other. The posting URL the value was recorded with is the witness a
    renumber does not touch."""

    R100, R200 = "https://jobs.example/mercy/r-100", "https://jobs.example/mercy/r-200"

    @property
    def ROWS(self):
        # After the renumber: R-100 now holds #3, the number R-200 was recorded under.
        return data.parse_applications_text(_apps(
            (1, "Acme", "Eng", "Evaluated"), (2, "Gamma", "New", "Evaluated"),
            (3, "Mercy", "Rep", "Evaluated", f"req R-100 — {self.R100}"),
            (4, "Mercy", "Rep", "Evaluated", f"req R-200 — {self.R200}")))

    def _num(self, key, value):
        row = data.row_locator(self.ROWS)(key, value)
        return row and row["num"]

    def test_the_url_outranks_a_key_with_the_same_identity(self):
        assert self._num("3", _ident("Applied", "Mercy", "Rep", url=self.R200)) == "4"
        assert self._num("3", _ident("Applied", "Mercy", "Rep", url=self.R100)) == "3"

    def test_away_from_any_key_it_still_finds_its_req(self):
        assert self._num("9", _ident("Applied", "Mercy", "Rep", url=self.R200)) == "4"

    def test_a_url_no_row_has_falls_back_to_a_lone_identity_and_no_further(self):
        # Re-evaluated onto another posting, or the cloud's copy under another
        # board's URL: the one row with the identity, but never one of two.
        assert self._num("1", _ident("Applied", "Gamma", "New", url="https://other/9")) == "2"
        assert self._num("3", _ident("Applied", "Mercy", "Rep", url="https://other/9")) is None

    def test_parsed_rows_carry_it_for_the_board_to_send_back(self):
        assert [r["posting_url"] for r in self.ROWS] == ["", "", self.R100, self.R200]

    def test_target_row_takes_it_from_a_stale_tab(self):
        assert data.target_row(self.ROWS, "3", "Mercy", "Rep", self.R200)["num"] == "4"

    def test_the_writers_record_it(self, tmp_path):
        rows = self.ROWS
        data.record_row_status(rows, rows[3], "Applied")
        assert data.load_status_overrides() == {
            "4": _ident("Applied", "Mercy", "Rep", url=self.R200, req="R-200")}
        apps = tmp_path / "applications.md"
        apps.write_text(_apps(*[(int(r["num"]), r["company"], r["role"], "Evaluated", r["notes"])
                                for r in rows]), encoding="utf-8")
        data.record_status_changes(apps, [("3", "Discarded", "Mercy", "Rep")])
        assert data.load_status_overrides() == {
            "4": _ident("Applied", "Mercy", "Rep", url=self.R200, req="R-200"),   # the other req's, kept
            "3": _ident("Discarded", "Mercy", "Rep", url=self.R100, req="R-100")}


    def test_a_posting_moved_on_is_found_in_its_rows_notes(self):
        """A re-evaluation onto a re-post keeps the old Notes first, so the
        posting the change was made on is still in its row's cell — the witness
        when two rows share the title and neither req id was recorded."""
        r300 = "https://jobs.example/mercy/r-300"
        rows = data.parse_applications_text(_apps(
            (2, "Mercy", "Rep", "Evaluated", self.R100),
            (3, "Mercy", "Rep", "Evaluated", f"{self.R200} — Re-eval 2026-12-04 (4.0→4.2): {r300}")))
        assert [r["posting_url"] for r in rows] == [self.R100, r300]
        locate = data.row_locator(rows)
        assert locate("3", _ident("Applied", "Mercy", "Rep", url=self.R200))["num"] == "3"
        assert locate("2", _ident("Applied", "Mercy", "Rep", url=self.R200))["num"] == "3"

    def test_a_req_id_tells_apart_what_the_url_no_longer_does(self):
        rows = data.parse_applications_text(_apps(
            (2, "Mercy", "Rep", "Evaluated", "https://x/1"),
            (3, "Mercy", "Rep", "Evaluated", "req R-200 — https://x/3"),
            (4, "Mercy", "Rep", "Evaluated", "https://x/4")))
        assert data.row_locator(rows)("9", _ident("Applied", "Mercy", "Rep", url="https://x/gone",
                                                  req="R-200"))["num"] == "3"

    def test_a_req_id_that_disagrees_is_another_opening(self):
        """The cloud kept R-100 and the board's R-200 went with the merge: by
        title alone the change fell back onto R-100, the one row left — on the
        board, in a stale tab's write, and in what Push sent."""
        rows = data.parse_applications_text(_apps(
            (1, "Acme", "Eng", "Evaluated"), (2, "Mercy", "Rep", "Evaluated", f"req R-100 — {self.R100}")))
        locate = data.row_locator(rows)
        assert locate("3", _ident("Applied", "Mercy", "Rep", url=self.R200, req="R-200")) is None
        assert locate("2", _ident("Applied", "Mercy", "Rep", req="R-200")) is None
        assert data.target_row(rows, "3", "Mercy", "Rep", self.R200, "R-200") is None
        # A row with no req id says nothing either way; the lone fallback stands.
        assert locate("3", _ident("Applied", "Acme", "Eng", url="https://x/9", req="R-1"))["num"] == "1"

    def test_two_rows_sharing_identity_and_posting_are_told_apart_by_the_key(self):
        rows = data.parse_applications_text(_apps(
            (2, "Mercy", "Rep", "Evaluated", self.R100), (3, "Mercy", "Rep", "Evaluated", self.R100)))
        locate = data.row_locator(rows)
        assert locate("3", _ident("Applied", "Mercy", "Rep", url=self.R100))["num"] == "3"
        assert locate("9", _ident("Applied", "Mercy", "Rep", url=self.R100)) is None

    def test_parsed_rows_carry_the_req_id_merge_tracker_reads(self):
        assert [r["req_id"] for r in self.ROWS] == ["", "", "R-100", "R-200"]


class TestPutOverride:
    """Keys are slots, so a write must neither overwrite another row's pending
    change nor leave an older change to the same row racing it."""

    @property
    def ROWS(self):
        return data.parse_applications_text(_apps(
            (1, "Acme", "Eng", "Evaluated"), (2, "Gamma", "New", "Evaluated"),
            (3, "Beta", "Analyst", "Evaluated")))

    def test_another_rows_change_in_the_slot_is_moved_not_lost(self):
        overrides = {"2": _ident("Applied", "Beta", "Analyst")}          # Beta, before a renumber
        data._put_override(overrides, "2", _ident("Rejected", "Gamma", "New"),
                           data.row_locator(self.ROWS))
        assert overrides == {"2": _ident("Rejected", "Gamma", "New"),
                             "2~1": _ident("Applied", "Beta", "Analyst")}
        assert data.row_locator(self.ROWS)("2~1", overrides["2~1"])["num"] == "3"

    def test_an_older_change_to_the_same_row_is_superseded(self):
        overrides = {"2": _ident("Applied", "Beta", "Analyst")}
        data._put_override(overrides, "3", _ident("Interview", "Beta", "Analyst"),
                           data.row_locator(self.ROWS))
        assert overrides == {"3": _ident("Interview", "Beta", "Analyst")}

    def test_without_a_tracker_the_identity_decides(self):
        overrides = {"2": _ident("Applied", "Beta", "Analyst")}
        data._put_override(overrides, "2", _ident("Rejected", "Gamma", "New"))
        assert set(overrides) == {"2", "2~1"}
        data._put_override(overrides, "2", _ident("Offer", "Gamma", "New"))
        assert overrides["2"] == _ident("Offer", "Gamma", "New") and len(overrides) == 2

    def test_a_bare_change_moved_out_of_its_slot_is_given_its_rows_identity(self):
        """A bare value means "the row at this key", which names nothing in a
        spare slot — so it would be dropped as "no row has that number"."""
        overrides = {"2": "Applied"}                                     # a drag from before, on Gamma
        data._put_override(overrides, "2", _ident("Rejected", "Beta", "Analyst"),
                           data.row_locator(self.ROWS))
        assert overrides == {"2": _ident("Rejected", "Beta", "Analyst"),
                             "2~1": _ident("Applied", "Gamma", "New")}
        assert data.stamp_bare_overrides(overrides, self.ROWS) == []

    def test_without_a_tracker_two_reqs_with_one_title_are_two_rows(self):
        overrides = {"2": _ident("Applied", "Mercy", "Rep", url="https://x/100")}
        data._put_override(overrides, "2", _ident("Rejected", "Mercy", "Rep", url="https://x/200"))
        assert set(overrides) == {"2", "2~1"}

    def test_record_status_changes_anchors_a_change_that_names_no_row(self, tmp_path):
        apps = tmp_path / "applications.md"
        apps.write_text(_apps(*[(int(r["num"]), r["company"], r["role"], "Evaluated")
                                for r in self.ROWS]), encoding="utf-8")
        data.record_status_changes(apps, [("3", "Discarded", "", "")])
        assert data.load_status_overrides() == {"3": _ident("Discarded", "Beta", "Analyst")}


    def test_a_persons_write_replaces_a_change_no_row_can_be_told_to_be(self):
        """Two rows share the title and the recorded posting is in neither: the
        old change is shown nowhere and pushed nowhere, so moved aside to `3~1`
        it would sit in the map for good."""
        rows = data.parse_applications_text(_apps(
            (2, "Mercy", "Rep", "Evaluated", "https://x/100"),
            (3, "Mercy", "Rep", "Evaluated", "https://x/300")))
        overrides = {"3": _ident("Applied", "Mercy", "Rep", url="https://x/200"),
                     "9": _ident("Offer", "Mercy", "Rep", url="https://x/gone")}
        data._put_override(overrides, "3", data._row_value("Applied", rows[1]),
                           data.row_locator(rows), replace_stranded=True)
        assert overrides == {"3": _ident("Applied", "Mercy", "Rep", url="https://x/300")}

    def test_record_row_status_is_that_persons_write(self):
        rows = data.parse_applications_text(_apps(
            (2, "Mercy", "Rep", "Evaluated", "https://x/100"),
            (3, "Mercy", "Rep", "Evaluated", "https://x/300")))
        data.save_status_overrides({"3": _ident("Applied", "Mercy", "Rep", url="https://x/200")})
        data.record_row_status(rows, rows[1], "Applied")
        assert list(data.load_status_overrides()) == ["3"]

    def test_another_writer_leaves_a_stranded_change_alone(self):
        rows = data.parse_applications_text(_apps(
            (2, "Mercy", "Rep", "Evaluated", "https://x/100"),
            (3, "Mercy", "Rep", "Evaluated", "https://x/300")))
        overrides = {"9": _ident("Offer", "Mercy", "Rep", url="https://x/gone")}
        data._put_override(overrides, "3", data._row_value("Discarded", rows[1]),
                           data.row_locator(rows))
        assert set(overrides) == {"3", "9"}

    def test_record_status_changes_supersedes_an_older_change_to_the_row(self, tmp_path):
        """Beta's drag is still under #2, the slot it had before a Refresh;
        the handoff's outcome on Beta (#3) must replace it, not race it."""
        apps = tmp_path / "applications.md"
        apps.write_text(_apps(*[(int(r["num"]), r["company"], r["role"], "Evaluated")
                                for r in self.ROWS]), encoding="utf-8")
        data.save_status_overrides({"2": _ident("Applied", "Beta", "Analyst")})
        data.record_status_changes(apps, [("3", "Interview", "Beta", "Analyst")])
        assert data.load_status_overrides() == {"3": _ident("Interview", "Beta", "Analyst")}


class TestPlanPush:
    """What Push does with each override: placed on its local row, as the
    board places it, then dispatched only when the CLOUD tracker has that row
    under that number — edit-tracker applies a payload by number alone — and
    written locally when the cloud lacks the role."""

    CLOUD = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Acme", "Eng", "Evaluated"),
                  (3, "Gamma", "New", "Evaluated"))
    LOCAL = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Acme", "Eng", "Evaluated"),
                  (3, "Gamma", "New", "Evaluated"), (4, "Beta", "Analyst", "Evaluated"))

    def test_the_second_of_two_same_titled_reqs_gets_its_own_number(self):
        plan = data.plan_push(self.LOCAL, self.CLOUD, {"2": _ident("Applied", "Acme", "Eng")})
        assert nameless(plan["payload"]) == {"2": "Applied"} and plan["dispatched"] == ["2"]

    def test_a_local_only_row_is_written_locally_never_dispatched(self):
        plan = data.plan_push(self.LOCAL, self.CLOUD, {"4": _ident("Applied", "Beta", "Analyst"),
                                                       "3": "SKIP"})
        assert nameless(plan["payload"]) == {"3": "SKIP"}
        assert plan["local"] == [("4", "4", _ident("Applied", "Beta", "Analyst"))]

    def test_a_bare_local_only_row_is_written_locally(self):
        plan = data.plan_push(self.LOCAL, self.CLOUD, {"4": "Applied"})
        assert plan["payload"] == {} and plan["local"][0][:2] == ("4", "4")

    def test_what_names_nothing_is_dropped_or_kept(self):
        plan = data.plan_push(self.LOCAL, self.CLOUD, {
            "9": "Applied",                                           # bare, no row
            "90": _ident("Discarded", "GhostCo", "Closed"),           # a closed role, gone
            "91": _ident("Applied", "OtherCo", "Dev"),                # may appear later
        })
        assert sorted(plan["dropped"]) == ["9", "90"] and plan["unresolved"] == ["91"]
        assert plan["payload"] == {} and plan["local"] == []

    def test_a_row_the_cloud_has_under_another_number_is_kept(self):
        """A third Acme/Eng req added here since the last pull: the cloud has
        the identity, so the next Refresh settles whether this row is the
        cloud's copy or another req — written locally now, that Refresh would
        replace it, and resolved in the cloud by title it would mark a req the
        person did not touch."""
        cloud = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Acme", "Eng", "Evaluated"))
        local = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Acme", "Eng", "Evaluated"),
                      (3, "Acme", "Eng", "Evaluated"))
        plan = data.plan_push(local, cloud, {"3": _ident("Applied", "Acme", "Eng")})
        assert plan["local"] == [] and plan["unresolved"] == ["3"] and plan["payload"] == {}

    def test_it_acts_on_the_row_the_board_shows_it_on(self):
        """The board places an override over the local tracker; Push must not
        resolve it a second way. Here the only Acme/Eng req the cloud has is
        not the one the person moved, which the posting URL says."""
        cloud = _apps((1, "Acme", "Eng", "Evaluated", "https://x/a"))
        local = cloud + "| 2 | 2026-12-01 | Acme | Eng | 4.0/5 | Evaluated | ❌ | [002](reports/002.md) | https://x/b |\n"
        value = _ident("Applied", "Acme", "Eng", url="https://x/b")
        rows = data.parse_applications_text(local)
        data.apply_pending_overlay(rows, {"2": value})
        assert [r["status_canonical"] for r in rows] == ["Evaluated", "Applied"]
        plan = data.plan_push(local, cloud, {"2": value})
        assert plan["payload"] == {} and plan["unresolved"] == ["2"]

    def test_write_local_statuses_checks_the_row_is_still_the_one(self, tmp_path):
        apps = tmp_path / "applications.md"
        apps.write_text(self.LOCAL, encoding="utf-8")
        written = data.write_local_statuses(apps, [
            ("4", "4", _ident("Applied", "Beta", "Analyst")),
            ("x", "3", _ident("Applied", "Beta", "Analyst")),         # #3 is Gamma
        ])
        assert written == ["4"]
        rows = {r["num"]: r for r in data.parse_applications(apps, commutable=())}
        assert rows["4"]["status_canonical"] == "Applied"
        assert rows["3"]["status_canonical"] == "Evaluated"


    def test_a_local_number_the_cloud_gives_another_role_is_not_dispatched(self):
        """The local #2 is Beta, the cloud's #2 Gamma (a copy pulled before the
        board's last merge, or one whose merge failed): the number alone would
        send Beta's change to Gamma."""
        cloud = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Gamma", "New", "Evaluated"))
        local = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Beta", "Analyst", "Evaluated"))
        plan = data.plan_push(local, cloud, {"2": _ident("Applied", "Beta", "Analyst")})
        assert plan["payload"] == {} and plan["local"] == [("2", "2", _ident("Applied", "Beta", "Analyst"))]

    def test_one_number_holding_two_reqs_is_not_one_row(self):
        """Nor is R-200 the cloud's at all: no cloud row is that req, so its
        change is saved here — on the row the next merge keeps beside R-100
        (reconcile_trackers), by the same test."""
        cloud = _apps((1, "Mercy", "Rep", "Evaluated", "req R-100 — https://x/1"))
        local = _apps((1, "Mercy", "Rep", "Evaluated", "req R-200 — https://x/2"))
        value = _ident("Applied", "Mercy", "Rep", url="https://x/2", req="R-200")
        plan = data.plan_push(local, cloud, {"1": value})
        assert plan["payload"] == {} and plan["local"] == [("1", "1", value)]
        merged, _ = data.reconcile_trackers(cloud, local, set())
        assert [r["req_id"] for r in data.parse_applications_text(merged)] == ["R-100", "R-200"]

    def test_a_req_the_cloud_has_under_another_number_is_still_kept(self):
        """Req ids that agree are one role: the cloud has it at #1, so the
        change is kept for the pull that drops this row and places it there."""
        cloud = _apps((1, "Mercy", "Rep", "Evaluated", "req R-200 — https://x/2"))
        local = _apps((1, "Acme", "Eng", "Evaluated"),
                      (2, "Mercy", "Rep", "Evaluated", "req R-200 — https://x/2"))
        value = _ident("Applied", "Mercy", "Rep", url="https://x/2", req="R-200")
        plan = data.plan_push(local, cloud, {"2": value})
        assert plan["local"] == [] and plan["unresolved"] == ["2"]

    def test_a_discard_on_a_row_the_board_shows_is_kept_like_any_status(self):
        """Dropping a Discard is for one whose row is gone; a person's own
        Discard on a row the cloud has under another number is kept, as every
        other status there is."""
        cloud = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Acme", "Eng", "Evaluated"))
        local = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Acme", "Eng", "Evaluated"),
                      (3, "Acme", "Eng", "Evaluated"))
        plan = data.plan_push(local, cloud, {"3": _ident("Discarded", "Acme", "Eng")})
        assert plan["unresolved"] == ["3"] and plan["dropped"] == []

    def test_write_local_statuses_saves_nothing_from_a_tracker_it_cannot_read(self, tmp_path):
        assert data.write_local_statuses(tmp_path / "missing.md", [
            ("4", "4", _ident("Applied", "Beta", "Analyst"))]) == []


class TestPersonStatusCarryovers:
    """A status only a person sets, on a row the cloud now has at only the
    pipeline's status, is carried instead of overwritten."""

    CLOSED = "x — Closed 2026-12-01 (liveness re-check: HTTP 404)"

    def _carry(self, local_status, cloud_status, local_notes="x", cloud_notes="x"):
        local = data.parse_applications_text(_apps((7, "Beta", "Analyst", local_status, local_notes)))
        cloud = data.parse_applications_text(_apps((3, "Beta", "Analyst", cloud_status, cloud_notes)))
        return [(row["num"], value) for row, value in
                data.person_status_carryovers(local, cloud, today="2026-12-05")]

    def test_applied_over_the_evaluators_statuses(self):
        assert self._carry("Applied", "Evaluated") == [("3", _ident("Applied", "Beta", "Analyst"))]
        assert self._carry("Interview", "SKIP") == [("3", _ident("Interview", "Beta", "Analyst"))]

    def test_a_persons_discard_is_carried_and_the_rechecks_is_not(self):
        assert self._carry("Discarded", "Evaluated")[0][1]["status"] == "Discarded"
        assert self._carry("Discarded", "Evaluated", local_notes=self.CLOSED) == []

    def test_over_a_recheck_discard_it_carries_the_by_hand_mark(self):
        ((num, value),) = self._carry("Applied", "Discarded", cloud_notes=self.CLOSED)
        assert value["note"] == "Set Applied 2026-12-05 (by hand)"

    def test_nothing_where_the_cloud_holds_a_persons_status_or_the_local_one_is_not(self):
        assert self._carry("Applied", "Rejected") == []
        assert self._carry("SKIP", "Evaluated") == []
        assert self._carry("Evaluated", "SKIP") == []
        assert self._carry("Applied", "Applied") == []

    def test_a_cloud_discard_with_no_recheck_mark_is_a_persons_and_kept(self):
        # Deliberate: only the re-check's own Discard is the pipeline's to overrule.
        assert self._carry("Applied", "Discarded") == []

    def test_nothing_for_a_title_two_reqs_share(self):
        local = data.parse_applications_text(_apps((7, "Beta", "Analyst", "Applied")))
        cloud = data.parse_applications_text(_apps((3, "Beta", "Analyst", "Evaluated"),
                                                   (4, "Beta", "Analyst", "Evaluated")))
        assert data.person_status_carryovers(local, cloud) == []
        # ...on either side.
        local = data.parse_applications_text(_apps((7, "Beta", "Analyst", "Evaluated"),
                                                   (8, "Beta", "Analyst", "Applied")))
        cloud = data.parse_applications_text(_apps((3, "Beta", "Analyst", "Evaluated")))
        assert data.person_status_carryovers(local, cloud) == []

    def test_not_a_status_the_last_pulled_cloud_tracker_held(self):
        """Then the local Applied was the cloud's, mirrored, and the cloud moved
        it since — another board, a hand-run Edit Tracker — which is that
        writer's change, not this board's to undo."""
        local = data.parse_applications_text(_apps((3, "Beta", "Analyst", "Applied")))
        cloud = data.parse_applications_text(_apps((3, "Beta", "Analyst", "Evaluated")))
        def carry(*previous):
            return data.person_status_carryovers(
                local, cloud, previous_rows=data.parse_applications_text(_apps(*previous)))
        assert carry((3, "Beta", "Analyst", "Applied")) == []
        assert len(carry((3, "Beta", "Analyst", "Evaluated"))) == 1   # set here, not yet sent
        assert len(carry((1, "Acme", "Eng", "Evaluated"))) == 1       # the cloud just picked it up

    def test_stamp_bare_overrides_needs_rows_to_judge_by(self):
        overrides = {"7": "Applied"}
        assert data.stamp_bare_overrides(overrides, []) == [] and overrides == {"7": "Applied"}

    def test_pushed_off_their_row(self):
        local = data.parse_applications_text(_apps((1, "Acme", "Eng", "Evaluated"),
                                                   (2, "Beta", "Analyst", "Evaluated")))
        cloud = data.parse_applications_text(_apps((1, "Acme", "Eng", "Evaluated"),
                                                   (2, "Gamma", "New", "Evaluated")))
        off = data.pushed_off_their_row({"1": "Applied", "2": "Applied", "5": "SKIP"}, local, cloud)
        assert [(k, v) for k, _, v in off] == [("2", _ident("Applied", "Beta", "Analyst")),
                                               ("5", None)]


class TestTwoReqsOneTitle:
    """merge-tracker keeps two rows apart when their Notes carry req ids that
    differ; a carry or a pushed entry judged by title alone treated them as
    one and marked the req the person never touched."""

    def test_a_status_is_not_carried_onto_another_req(self):
        local = data.parse_applications_text(_apps((7, "Mercy", "Rep", "Applied", "req R-200")))
        cloud = data.parse_applications_text(_apps((3, "Mercy", "Rep", "Evaluated", "req R-100")))
        assert data.person_status_carryovers(local, cloud) == []
        same = data.parse_applications_text(_apps((3, "Mercy", "Rep", "Evaluated", "req R-200")))
        assert len(data.person_status_carryovers(local, same)) == 1

    def test_req_ids_pair_two_same_titled_reqs_req_by_req(self):
        """Told apart by their req ids, two reqs on each side are two pairs —
        not, as by title alone, a title nothing can be carried for."""
        local = data.parse_applications_text(_apps((2, "Mercy", "Rep", "Evaluated", "req R-100"),
                                                   (3, "Mercy", "Rep", "Applied", "req R-200")))
        cloud = data.parse_applications_text(_apps((2, "Mercy", "Rep", "Evaluated", "req R-100"),
                                                   (3, "Mercy", "Rep", "Evaluated", "req R-200")))
        ((row, value),) = data.person_status_carryovers(local, cloud)
        assert row["num"] == "3" and value == _ident("Applied", "Mercy", "Rep", req="R-200")
        # ...and a status the last pull's cloud held for the OTHER req is not this one's.
        previous = data.parse_applications_text(_apps((2, "Mercy", "Rep", "Applied", "req R-100")))
        assert len(data.person_status_carryovers(local, cloud, previous_rows=previous)) == 1
        previous = data.parse_applications_text(_apps((3, "Mercy", "Rep", "Applied", "req R-200")))
        assert data.person_status_carryovers(local, cloud, previous_rows=previous) == []

    def test_a_row_without_a_req_id_pairs_with_neither(self):
        local = data.parse_applications_text(_apps((2, "Mercy", "Rep", "Applied")))
        cloud = data.parse_applications_text(_apps((2, "Mercy", "Rep", "Evaluated", "req R-100"),
                                                   (3, "Mercy", "Rep", "Evaluated", "req R-200")))
        assert data.person_status_carryovers(local, cloud) == []

    def test_the_merge_keeps_the_other_req(self):
        """merge-tracker's own rule: req ids that disagree are two openings. On
        title alone the merge dropped the local req — with whatever status a
        Push had saved on it."""
        cloud = _apps((1, "Mercy", "Rep", "Evaluated", "req R-100"))
        local = _apps((1, "Mercy", "Rep", "Applied", "req R-200"),
                      (2, "Mercy", "Rep", "Interview", "req R-100"),
                      (3, "Mercy", "Rep", "Offer"))
        rows = data.parse_applications_text(data.reconcile_trackers(cloud, local, set())[0])
        assert [(r["num"], r["req_id"], r["status"]) for r in rows] == [
            ("1", "R-100", "Evaluated"), ("2", "R-200", "Applied")]

    def test_the_merge_keeps_a_req_whose_label_is_spelled_out(self):
        """"Req ID: 2422" read as no req id, so the Refresh took this board's
        opening for the cloud's 1311 and dropped it."""
        cloud = _apps((1, "Mercy", "Rep", "Evaluated", "Req ID: 1311"))
        local = _apps((1, "Mercy", "Rep", "Evaluated", "Req ID: 1311"),
                      (2, "Mercy", "Rep", "Applied", "Req ID: 2422"))
        rows = data.parse_applications_text(data.reconcile_trackers(cloud, local, set())[0])
        assert [(r["req_id"], r["status"]) for r in rows] == [
            ("1311", "Evaluated"), ("2422", "Applied")]

    def test_a_pushed_entry_on_another_req_is_off_its_row(self):
        local = data.parse_applications_text(_apps((2, "Mercy", "Rep", "Evaluated", "req R-200")))
        cloud = data.parse_applications_text(_apps((2, "Mercy", "Rep", "Evaluated", "req R-100")))
        ((key, _, value),) = data.pushed_off_their_row({"2": "Applied"}, local, cloud)
        assert key == "2" and value == _ident("Applied", "Mercy", "Rep", req="R-200")


class TestOnePostingIsOneRole:
    """A req id is read out of Notes a model wrote, and merge-tracker's
    REQ_NUMBER_RE reads one in "posting 30+ days old" and "job 2 of 3": the
    board's and the daily's evaluations of ONE posting can carry two ids by
    accident. Both rows naming that job-board posting is the stronger witness
    (`data._two_openings`) — at the merge, the carry, the locator and Push
    alike. Only agreement counts: a posting that differs keeps folding exactly
    as it did, since a re-post and another board's copy are folded on purpose."""

    URL, OTHER = ("https://www.linkedin.com/jobs/view/4012345678",
                  "https://www.linkedin.com/jobs/view/4012345679")
    LOCAL = f"{URL} — strong fit; posting 30+ days old"
    CLOUD = f"{URL} — good match, job 2 of 3 openings"

    # The daily's link is the canonical one JobSpy builds; an Add-Job stores
    # the one the person pasted, as pasted.
    SPELLINGS = [
        ("https://www.linkedin.com/jobs/view/4012345678",
         "https://www.linkedin.com/jobs/view/4012345678/"),
        ("https://www.linkedin.com/jobs/view/4012345678",
         "https://www.linkedin.com/jobs/view/4012345678/?trackingId=abc&refId=def"),
        ("https://www.linkedin.com/jobs/view/4012345678",
         "https://www.linkedin.com/jobs/search/?currentJobId=4012345678"),
        ("https://www.indeed.com/viewjob?jk=0123456789abcdef",
         "https://www.indeed.com/viewjob?jk=0123456789abcdef&from=serp&vjs=3"),
        ("https://www.indeed.com/viewjob?jk=0123456789abcdef",
         "https://www.indeed.com/jobs?q=nurse&vjk=0123456789abcdef"),
    ]
    SPELLING_IDS = ["trailing-slash", "tracking-params", "current-job-id", "indeed-serp", "indeed-vjk"]

    def test_the_two_notes_read_as_two_req_ids(self):
        rows = data.parse_applications_text(_apps((1, "Mercy", "Rep", "Evaluated", self.LOCAL),
                                                  (2, "Mercy", "Rep", "Evaluated", self.CLOUD)))
        assert [(r["posting_url"], r["req_id"]) for r in rows] == [(self.URL, "30"), (self.URL, "2")]

    def test_the_merge_folds_the_boards_row_onto_the_clouds(self):
        """Kept as local-only, one posting was two cards: the person's Applied
        on one, the cloud's Evaluated on the other."""
        cloud = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Mercy", "Rep", "Evaluated", self.CLOUD))
        local = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Mercy", "Rep", "Applied", self.LOCAL))
        assert data.reconcile_trackers(cloud, local, set()) == (cloud, [])

    def test_the_persons_status_is_carried_onto_the_clouds_row(self):
        local = data.parse_applications_text(_apps((5, "Mercy", "Rep", "Applied", self.LOCAL)))
        cloud = data.parse_applications_text(_apps((2, "Mercy", "Rep", "Evaluated", self.CLOUD)))
        ((row, value),) = data.person_status_carryovers(local, cloud)
        assert row["num"] == "2"
        assert value == _ident("Applied", "Mercy", "Rep", url=self.URL, req="2")

    def test_a_change_recorded_on_the_boards_row_is_placed_on_the_clouds(self):
        rows = data.parse_applications_text(_apps((1, "Acme", "Eng", "Evaluated"),
                                                  (2, "Mercy", "Rep", "Evaluated", self.CLOUD)))
        value = _ident("Applied", "Mercy", "Rep", url=self.URL, req="30")
        assert data.row_locator(rows)("5", value)["num"] == "2"
        assert data.target_row(rows, "5", "Mercy", "Rep", self.URL, "30")["num"] == "2"

    def test_push_dispatches_it_under_the_clouds_number(self):
        local = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Mercy", "Rep", "Evaluated", self.LOCAL))
        cloud = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Mercy", "Rep", "Evaluated", self.CLOUD))
        value = _ident("Applied", "Mercy", "Rep", url=self.URL, req="30")
        plan = data.plan_push(local, cloud, {"2": value})
        assert nameless(plan["payload"]) == {"2": "Applied"} and plan["local"] == []

    def test_two_changes_naming_the_posting_share_a_slot(self):
        overrides = {"2": _ident("Applied", "Mercy", "Rep", url=self.URL, req="30")}
        data._put_override(overrides, "2", _ident("Offer", "Mercy", "Rep", url=self.URL, req="2"))
        assert overrides == {"2": _ident("Offer", "Mercy", "Rep", url=self.URL, req="2")}

    @pytest.mark.parametrize("daily, pasted", SPELLINGS, ids=SPELLING_IDS)
    def test_a_pasted_link_is_the_dailys_posting(self, daily, pasted):
        """An Add-Job keeps the link as pasted. Compared as strings it was
        another posting than the daily's, so the two rows stayed two cards and
        the person's Applied was never carried — while Add-Job itself refused
        the same link as already on the board (`screen.posting_key`)."""
        local_md = _apps((1, "Acme", "Eng", "Evaluated"),
                         (2, "Mercy", "Rep", "Applied", f"{pasted} — strong fit; posting 30+ days old"))
        cloud_md = _apps((1, "Acme", "Eng", "Evaluated"),
                         (2, "Mercy", "Rep", "Evaluated", f"{daily} — good match, job 2 of 3 openings"))
        assert data.reconcile_trackers(cloud_md, local_md, set()) == (cloud_md, [])
        local = data.parse_applications_text(local_md)
        cloud = data.parse_applications_text(cloud_md)
        ((row, _),) = data.person_status_carryovers(local, cloud)
        assert row["num"] == "2"
        value = _ident("Applied", "Mercy", "Rep", url=pasted, req="30")
        assert data.row_locator(cloud)("7", value)["num"] == "2"
        assert nameless(data.plan_push(local_md, cloud_md, {"2": value})["payload"]) == {"2": "Applied"}
        overrides = {"2": value}
        data._put_override(overrides, "2", _ident("Offer", "Mercy", "Rep", url=daily, req="2"))
        assert list(overrides) == ["2"]

    def test_a_pasted_link_places_beside_another_row_of_the_title(self):
        """With a second cloud row of the title that has no req id, the title
        alone matches two rows; only the posting says which one the change
        was made on."""
        cloud = data.parse_applications_text(_apps(
            (1, "Mercy", "Rep", "Evaluated", f"{self.URL} — job 2 of 3 openings"),
            (2, "Mercy", "Rep", "Evaluated", self.OTHER)))
        value = _ident("Applied", "Mercy", "Rep", url=f"{self.URL}/?trackingId=abc", req="30")
        assert data.row_locator(cloud)("7", value)["num"] == "1"

    def test_two_reqs_on_two_postings_stay_apart(self):
        local_md = _apps((1, "Acme", "Eng", "Evaluated"),
                         (2, "Mercy", "Rep", "Applied", f"req R-200 — {self.OTHER}"))
        cloud_md = _apps((1, "Acme", "Eng", "Evaluated"),
                         (2, "Mercy", "Rep", "Evaluated", f"req R-100 — {self.URL}"))
        merged, _ = data.reconcile_trackers(cloud_md, local_md, set())
        assert [(r["num"], r["req_id"]) for r in data.parse_applications_text(merged)] == [
            ("1", ""), ("2", "R-100"), ("3", "R-200")]
        local = data.parse_applications_text(local_md)
        cloud = data.parse_applications_text(cloud_md)
        assert data.person_status_carryovers(local, cloud) == []
        value = _ident("Applied", "Mercy", "Rep", url=self.OTHER, req="R-200")
        assert data.row_locator(cloud)("2", value) is None
        assert data.plan_push(local_md, cloud_md, {"2": value})["local"] == [("2", "2", value)]
        overrides = {"2": _ident("Offer", "Mercy", "Rep", url=self.URL, req="R-100")}
        data._put_override(overrides, "2", value)
        assert set(overrides) == {"2", "2~1"}

    def test_one_title_on_two_postings_without_req_ids_folds_as_before(self):
        """No req id says two openings, so the title is one role: the cloud's
        copy of it under another URL (a re-post, the other board)."""
        local_md = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Mercy", "Rep", "Applied", self.OTHER))
        cloud_md = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Mercy", "Rep", "Evaluated", self.URL))
        assert data.reconcile_trackers(cloud_md, local_md, set()) == (cloud_md, [])
        local = data.parse_applications_text(local_md)
        cloud = data.parse_applications_text(cloud_md)
        ((row, _),) = data.person_status_carryovers(local, cloud)
        assert row["num"] == "2"
        value = _ident("Applied", "Mercy", "Rep", url=self.OTHER)
        assert data.row_locator(cloud)("7", value)["num"] == "2"
        assert nameless(data.plan_push(local_md, cloud_md, {"2": value})["payload"]) == {"2": "Applied"}


class TestARechecksDiscardIsAboutOnePosting:
    """The re-check's Discard says one posting is gone, so it is placed, kept
    and put back only on a row still on that posting (#316, #328); any other
    change is about the role."""

    A, B = "https://www.linkedin.com/jobs/view/111", "https://www.indeed.com/viewjob?jk=b222"
    MARK = "Closed 2026-12-01 (liveness re-check: HTTP 404)"
    CLOSURE = _ident("Discarded", "Mercy", "Rep", url=A, note=MARK)
    MOVED_ON = f"{A} — APPLY. Re-eval 2026-12-02 (4→4.5): {B} — APPLY"

    def _rows(self, *rows):
        return data.parse_applications_text(_apps(*[(n, "Mercy", "Rep", *rest) for n, *rest in rows]))

    @pytest.mark.parametrize("value, shown", [
        (CLOSURE, "Evaluated"),
        # A person's change is, whatever it was made on; so is one with no link.
        ({**CLOSURE, "note": "Set Discarded 2026-12-01 (by hand)"}, "Discarded"),
        (_ident("Applied", "Mercy", "Rep", url=A), "Applied"),
        (_ident("Discarded", "Mercy", "Rep", note=MARK), "Discarded"),
    ], ids=["the-rechecks", "by-hand", "applied", "no-link"])
    def test_it_is_not_shown_on_a_row_that_has_moved_on(self, value, shown):
        rows = self._rows((1, "Evaluated", self.MOVED_ON))
        data.apply_pending_overlay(rows, {"1": value})
        assert rows[0]["status_canonical"] == shown

    def test_it_is_not_sent_for_a_cloud_row_that_has_moved_on(self):
        local, cloud = (_apps((1, "Mercy", "Rep", "Evaluated", notes))
                        for notes in (f"{self.A} — APPLY", self.MOVED_ON))
        plan = data.plan_push(local, cloud, {"1": self.CLOSURE})
        assert (plan["payload"], plan["unresolved"]) == ({}, ["1"])
        applied = _ident("Applied", "Mercy", "Rep", url=self.A)
        assert nameless(data.plan_push(local, cloud, {"1": applied})["payload"]) == {"1": "Applied"}

    def test_guard_a_newer_change_to_that_row_still_replaces_it(self):
        """Guard, as on main: the merge's reopen. No longer placed on the row,
        the old Discard would wait beside it for good."""
        rows = self._rows((1, "Evaluated", self.MOVED_ON))
        overrides = {"1": self.CLOSURE}
        reopened = _ident("Evaluated", "Mercy", "Rep", url=self.B)
        data._put_override(overrides, "1", reopened, data.row_locator(rows))
        assert overrides == {"1": reopened}

    def test_a_persons_change_goes_to_the_open_card_of_the_title(self):
        """Applied set on a card the cloud's own evaluation has replaced: the
        closed card for an older posting is not where it belongs."""
        rows = self._rows((1, "Discarded", f"{self.A} — APPLY — {self.MARK}"),
                          (2, "Evaluated", "https://www.linkedin.com/jobs/view/333"))
        assert data.row_locator(rows)("9", _ident("Applied", "Mercy", "Rep", url=self.B)) is rows[1]

    def test_the_cloud_does_not_write_it_on_a_row_that_has_moved_on(self):
        """The Push waited behind a daily that evaluated the job posted again,
        and landed after it: the open role was Discarded in the cloud."""
        sent = {"1": {"status": "Discarded", "note": self.MARK, "url": self.A}}
        text = _apps((1, "Mercy", "Rep", "Evaluated", self.MOVED_ON))
        assert data.apply_cloud_overrides(text, sent) == (text, 0)
        on_it = _apps((1, "Mercy", "Rep", "Evaluated", self.A))
        (row,) = data.parse_applications_text(data.apply_cloud_overrides(on_it, sent)[0])
        assert row["status"] == "Discarded" and data.closed_by_recheck(row["notes"])

    def test_a_persons_discard_on_a_row_it_closed_reads_as_theirs(self):
        """Set on a card open here, it lands on a row the cloud has closed
        since: with no mark it was read as the re-check's, and the job posted
        again put it back to Evaluated."""
        text = _apps((1, "Mercy", "Rep", "Discarded", f"{self.A} — {self.MARK}"))
        sent = data.pushed_overlay_value(_ident("Discarded", "Mercy", "Rep", url=self.A,
                                                note=data.by_hand_note_for(self.A, "Discarded")))
        (row,) = data.parse_applications_text(data.apply_cloud_overrides(text, {"1": sent})[0])
        assert row["status"] == "Discarded" and not data.closed_by_recheck(row["notes"])

    def test_of_two_rows_that_held_its_posting_the_one_at_its_number(self):
        """A merge here moved the card on, and another row held the posting too:
        Applied was found on neither, and the merge reopened the role."""
        rows = self._rows((1, "Evaluated", self.MOVED_ON),
                          (2, "Evaluated", self.MOVED_ON.replace("b222", "c333")))
        applied = _ident("Applied", "Mercy", "Rep", url=self.A)
        locate = data.row_locator(rows)
        assert [locate(num, applied) for num in "129"] == [rows[0], rows[1], None]

    def test_closed_twice_in_a_day_it_is_still_the_rechecks(self):
        """Closed, lifted by hand and closed again: the second mark is the same
        words, and left out as a repeat, the lift read as the newest, and the
        Discard as a person's."""
        lifted = "Set Evaluated 2026-12-01 (by hand)"
        text = _apps((1, "Mercy", "Rep", "Evaluated", f"{self.A} — {self.MARK} — {lifted}"))
        assert data._edit_row_cells(text, "1", note=self.A) == text     # no mark, no repeat
        for _ in range(2):              # and no third time
            text = data._edit_row_cells(text, "1", status="Discarded", note=self.MARK)
        (row,) = data.parse_applications_text(text)
        assert row["notes"] == f"{self.A} — {self.MARK} — {lifted} — {self.MARK}"
        assert data.closed_by_recheck(row["notes"])

    def test_a_link_is_read_once_however_many_changes_wait(self, monkeypatch):
        """Each change waiting is looked up against every row, under the lock a
        drag waits on. With each link read again each time, a long re-check's
        closures held it past that wait, and a drag made meanwhile was lost."""
        read = []
        monkeypatch.setattr(data, "posting_key", lambda url: read.append(url) or url)
        data._posting.cache_clear()
        links = [f"https://www.linkedin.com/jobs/view/{i}" for i in range(1, 31)]
        rows = data.parse_applications_text(_apps(*[(i, "Mercy", f"Rep {i}", "Evaluated", link)
                                                    for i, link in enumerate(links, 1)]))
        waiting = {str(i): _ident("Discarded", "Mercy", f"Rep {i}", url=link, note=self.MARK)
                   for i, link in enumerate(links, 1)}
        try:
            data.apply_pending_overlay(rows, waiting)
        finally:
            data._posting.cache_clear()
        assert {row["status_canonical"] for row in rows} == {"Discarded"}
        assert sorted(read) == sorted(links)

    def test_its_receipt_is_settled_by_a_newer_evaluation(self):
        """A Push saved it on this board's own card, and a merge here has since
        evaluated the job posted again: put back, it closed the open role."""
        rows = self._rows((4, "Evaluated", self.MOVED_ON))
        assert data.settle_local_saves({"4": self.CLOSURE}, rows) == []
        ((_, row, back),) = data.settle_local_saves(
            {"4": _ident("Applied", "Mercy", "Rep", url=self.A)}, rows)
        assert row is rows[0] and data.override_status(back) == "Applied"

    def test_taken_back_it_keeps_its_posting(self):
        """A pushed one whose number the cloud gave away, on a row this board
        re-evaluated: rebuilt with the row's link, it named the open posting."""
        gone = data.parse_applications_text(_apps((1, "Gamma", "New", "Evaluated")))
        pushed = {"1": data.pushed_overlay_value(self.CLOSURE)}
        still = self._rows((1, "Evaluated", self.A))
        assert data.pushed_off_their_row(pushed, still, gone) == [("1", still[0], self.CLOSURE)]
        moved = self._rows((1, "Evaluated", self.MOVED_ON))
        assert data.pushed_off_their_row(pushed, moved, gone) == [("1", moved[0], None)]


class TestReqsBehindOneCareersPage:
    """Only a job board's key names one posting. A careers page names a site,
    and several openings of one employer can share it — a local Add-Job must
    give a link even when it pastes the JD, and the evaluator's own Notes may
    carry one — so two req ids that disagree behind it are two openings, as
    merge-tracker keeps them (its fuzzy tier splits on them), and a status set
    on one stays on that one."""

    PAGE = "https://careers.mercy.net/"

    def test_a_renumber_does_not_move_a_change_onto_the_other_req(self):
        """A Refresh gave the cloud one more row, so the req the change was
        made on moved from 5 to 6 and its old number names the other req."""
        rows = data.parse_applications_text(_apps(
            (1, "Acme", "Eng", "Evaluated"), (2, "Acme", "QA", "Evaluated"),
            (3, "Beta", "Ops", "Evaluated"), (4, "Gamma", "Dev", "Evaluated"),
            (5, "Mercy", "RN", "Evaluated", f"req R100 — {self.PAGE}"),
            (6, "Mercy", "RN", "Evaluated", f"req R200 — {self.PAGE}")))
        value = _ident("Applied", "Mercy", "RN", url=self.PAGE, req="R200")
        assert data.row_locator(rows)("5", value)["num"] == "6"
        other = _ident("Applied", "Mercy", "RN", url=self.PAGE, req="R100")
        assert data.row_locator(rows)("6", other)["num"] == "5"

    def test_a_status_is_carried_req_by_req(self):
        local = data.parse_applications_text(_apps(
            (5, "Mercy", "RN", "Applied", f"req R100 — {self.PAGE}")))
        cloud = data.parse_applications_text(_apps(
            (2, "Mercy", "RN", "Evaluated", f"req R100 — {self.PAGE}"),
            (3, "Mercy", "RN", "Evaluated", f"req R200 — {self.PAGE}")))
        ((row, value),) = data.person_status_carryovers(local, cloud)
        assert row["num"] == "2"
        assert value == _ident("Applied", "Mercy", "RN", url=self.PAGE, req="R100")

    def test_the_merge_keeps_the_other_req(self):
        local_md = _apps((1, "Acme", "Eng", "Evaluated"),
                         (2, "Mercy", "RN", "Applied", f"req R200 — {self.PAGE}"))
        cloud_md = _apps((1, "Acme", "Eng", "Evaluated"),
                         (2, "Mercy", "RN", "Evaluated", f"req R100 — {self.PAGE}"))
        merged, _ = data.reconcile_trackers(cloud_md, local_md, set())
        assert [(r["num"], r["req_id"], r["status"]) for r in data.parse_applications_text(merged)] == [
            ("1", "", "Evaluated"), ("2", "R100", "Evaluated"), ("3", "R200", "Applied")]
        value = _ident("Applied", "Mercy", "RN", url=self.PAGE, req="R200")
        assert data.plan_push(local_md, cloud_md, {"2": value})["local"] == [("2", "2", value)]


class TestLocalSaveReceipts:
    """Push's receipts for the statuses it saved on this board, judged at the
    next pull: confirmed where the row carries them, put back where not."""

    ROWS_MD = _apps((1, "Acme", "Eng", "Evaluated"), (2, "Beta", "Analyst", "Applied"))

    def test_a_receipt_is_anchored_to_its_row_and_superseded(self, tmp_path):
        apps, path = tmp_path / "applications.md", tmp_path / "saved.json"
        apps.write_text(self.ROWS_MD, encoding="utf-8")
        data.note_local_saves(path, apps, [("9", "Applied")])          # bare: no row at #9
        assert data.load_status_overrides(path) == {}
        data.note_local_saves(path, apps, [("2", "Applied")])
        data.note_local_saves(path, apps, [("2", _ident("Interview", "Beta", "Analyst"))])
        assert data.load_status_overrides(path) == {"2": _ident("Interview", "Beta", "Analyst")}
        # ...and under another slot (a receipt recorded before a renumber).
        data.save_status_overrides({"7": _ident("Applied", "Beta", "Analyst")}, path)
        data.note_local_saves(path, apps, [("2", _ident("Offer", "Beta", "Analyst"))])
        assert data.load_status_overrides(path) == {"2": _ident("Offer", "Beta", "Analyst")}

    def test_settling(self):
        rows = data.parse_applications_text(self.ROWS_MD)
        saved = {"2": _ident("Applied", "Beta", "Analyst"),
                 "5": _ident("Applied", "Acme", "Eng"),                # overwritten
                 "8": _ident("Applied", "Gone", "Role")}               # row gone
        assert data.settle_local_saves(saved, rows) == [
            ("5", rows[0], _ident("Applied", "Acme", "Eng"))]

    def test_a_receipt_whose_mark_is_gone_goes_back(self):
        """A by-hand Skip lift keeps the status, so the mark is what says it
        is there."""
        lift = "Set Evaluated 2026-12-06 (by hand)"
        rows = data.parse_applications_text(_apps(
            (1, "Acme", "Eng", "Evaluated", f"x — Decision: Skip — {lift}"),
            (2, "Beta", "Analyst", "Evaluated", "x — Decision: Skip")))
        saved = {"1": _ident("Evaluated", "Acme", "Eng", note=lift),
                 "2": _ident("Evaluated", "Beta", "Analyst", note=lift)}
        assert data.settle_local_saves(saved, rows) == [
            ("2", rows[1], _ident("Evaluated", "Beta", "Analyst", note=lift))]

    def test_a_carry_is_skipped_only_for_a_change_on_its_own_row(self):
        """Not for one on a same-titled req: the pull settles every receipt it
        judged, queued or not, so a skip there is the receipt lost."""
        rows = data.parse_applications_text(_apps((2, "Mercy", "Rep", "Evaluated", "https://x/a"),
                                                  (3, "Mercy", "Rep", "Evaluated", "https://x/b")))
        on_b = _ident("Interview", "Mercy", "Rep", url="https://x/b")
        on_a = _ident("Applied", "Mercy", "Rep", url="https://x/a")
        overrides = {"3": on_b}
        locate = data.row_locator(rows)
        assert data.queue_carried(overrides, [("2", rows[0], on_a)], locate) == [on_a]
        assert overrides == {"3": on_b, "2": on_a}
        newer = _ident("Offer", "Mercy", "Rep", url="https://x/a")
        overrides = {"3": newer}                                       # a slot from before a renumber
        assert data.queue_carried(overrides, [("2", rows[0], on_a)], locate) == []
        assert overrides == {"3": newer}


class TestRenderReportHtml:
    def test_renders_markdown_or_falls_back(self, tmp_path):
        f = tmp_path / "r.md"
        f.write_text("# Title\n\nSome **bold** text.", encoding="utf-8")
        html = data.render_report_html(f)
        # Either real markdown (markdown installed) or a <pre> fallback — both
        # must contain the source text.
        assert "Title" in html
        assert "bold" in html

    def test_markdown_renders_headings_when_available(self, tmp_path):
        pytest.importorskip("markdown")
        f = tmp_path / "r.md"
        f.write_text("# Heading One\n\nbody", encoding="utf-8")
        html = data.render_report_html(f)
        assert "<h1>" in html.lower()


class TestWidenListNesting:
    """Python-Markdown nests a list only four spaces in; a model nests the
    CommonMark way, two or three, which rendered flat. The pre-pass widens a
    copy for rendering."""

    def _html(self, text):
        pytest.importorskip("markdown")
        return data.render_markdown_html(data.widen_list_nesting(text))

    @pytest.mark.parametrize("pad", [2, 3, 4])
    def test_an_answer_nests_under_its_question(self, pad):
        sp = " " * pad
        html = self._html(f"1. Q one\n{sp}- answer one\n2. Q two\n{sp}- answer two\n")
        assert re.search(r"<li>Q one<ul>\s*<li>answer one</li>\s*</ul>\s*</li>", html)
        assert html.count("<li>") == 4 and html.count("<ol>") == 1

    def test_deeper_levels_and_four_space_text_are_kept(self):
        two = "- a\n  - b\n    - c\n- d\n"
        four = "- a\n    - b\n        - c\n- d\n"
        assert data.widen_list_nesting(two) == four
        assert data.widen_list_nesting(four) == four
        assert re.search(r"<li>b<ul>\s*<li>c</li>", self._html(two))

    def test_a_paragraph_after_a_blank_line_stays_in_its_item(self):
        html = self._html("1. Q one\n\n   The answer.\n\n2. Q two\n")
        assert re.search(r"<li>\s*<p>Q one</p>\s*<p>The answer\.</p>\s*</li>", html)
        assert html.count("<ol>") == 1

    def test_what_is_not_in_a_list_is_left_alone(self):
        text = ("Intro line\n  indented text\n\n```\n  - not an item\n\tcode\n```\n\n"
                "| a | b |\n|---|---|\n\n- - -\n\n  - after a rule\n")
        out = data.widen_list_nesting(text)
        assert "```\n  - not an item\n\tcode\n```" in out                 # a fence is not read
        assert "  indented text" in out and "- after a rule" in out
        assert "\n- - -\n" in out

    def test_a_heading_ends_the_lists(self):
        assert data.widen_list_nesting("- a\n  - b\n## H\n  - c\n") == \
            "- a\n    - b\n## H\n- c\n"

    @pytest.mark.parametrize("text", [
        "Two stories fit:\n1. Migration\n2. Audit\n\n   Both need numbers.\n",
        "**Phone screen:**\n- Keep the opener short.\n  - Lead with the migration.\n\n"
        "  Have the **pay target** ready.\n",
        "| 1 | migration |\n- Gap\n  - sub\n\n  Say so plainly.\n",
        "> A quote\n- a\n  - b\n\n  After it.\n",
        "1) Q\n   - a\n\n   More **detail**.\n",            # `1)` is no marker to it
    ], ids=["sentence", "bold-label", "table-row", "quote", "paren-marker"])
    def test_an_item_straight_under_text_opens_no_list(self, text):
        """Python-Markdown needs a blank line between text and a list, and
        reads an item line straight under a sentence, a label, a table row or a
        quote as that text's next line. Opening a list there moved the
        paragraph after the blank line four spaces in, which made it a code
        block with its markdown showing."""
        assert data.widen_list_nesting(text) == text
        assert self._html(text) == data.render_markdown_html(text)
        assert "<pre>" not in self._html(text)

    def test_a_list_opens_after_a_heading_a_rule_or_a_fence(self):
        assert data.widen_list_nesting("## H\n- a\n  - b\n") == "## H\n- a\n    - b\n"
        assert data.widen_list_nesting("x\n\n---\n- a\n  - b\n").endswith("- a\n    - b\n")
        assert data.widen_list_nesting("```\nc\n```\n- a\n  - b\n").endswith("- a\n    - b\n")
        # A fence or an indented rule at the margin ends the list above it, as
        # Python-Markdown splits the block there.
        assert data.widen_list_nesting("- a\n```\nc\n```\n  - b\n") == "- a\n```\nc\n```\n- b\n"
        assert data.widen_list_nesting("- a\n  - b\n  ---\n  - c\n") == "- a\n    - b\n  ---\n- c\n"

    @pytest.mark.parametrize("text", [
        "- a\n  - b\n\n````md\n```\n  - inner code\n```\n  - still code\n````\n",
        "- a\n\n```text\nx\n```python\n  - code item\n```\n",
    ], ids=["longer-fence", "info-string-line"])
    def test_a_fence_closes_only_on_its_own_marker(self, text):
        """Python-Markdown closes a fence on its exact marker alone on a line;
        closing on any run of three let a line inside the code block close it
        here, and the code's own list lines were re-indented."""
        code = text[text.index("\n\n") + 2:]
        assert data.widen_list_nesting(text).endswith(code)

    def test_an_indented_code_block_at_the_margin_is_left_as_written(self):
        text = "Config:\n\n    - name: x\n      value: 1\n    - name: y\n\n    - name: z\n\nAfter.\n"
        assert data.widen_list_nesting(text) == text
        assert "<pre><code>- name: x" in self._html(text)
        assert data.widen_list_nesting("## H\n    - c\n") == "## H\n    - c\n"

    def test_the_copy_grows_by_a_constant_a_line_however_deep_the_list(self):
        """Each level adds four spaces to everything under it, a fence's
        contents included, so a deep list over a long fence made a copy
        quadratic in the file; past _MAX_LIST_DEPTH levels an item is put
        beside the deepest one."""
        depth, lines = 400, 20000
        deep = "".join(" " * i + "- x\n" for i in range(depth))
        text = deep + "\n" + " " * (depth + 1) + "```\n" + "y\n" * lines + "```\n"
        out = data.widen_list_nesting(text)
        extra = 4 * data._MAX_LIST_DEPTH
        assert len(out) <= len(text) + extra * text.count("\n")
        assert max(len(ln) - len(ln.lstrip()) for ln in out.split("\n")
                   if ln.strip() == "y") <= depth + 1 + extra
        assert out.count("\n- x") == 0 and out.startswith("- x\n    - x\n        - x\n")


class TestReportHtmlIsInert:
    """A report is written by a model reading an untrusted posting, and the
    page inserts the rendered HTML with innerHTML: markup or a script URL
    copied out of a posting must reach the page as text, or as no URL."""

    NORMAL = (
        "# Acme — Platform Engineer\n\n"
        "**Score:** 4.2/5\n\n"
        "## Requirements Map\n\n"
        "| Requirement | Evidence |\n"
        "|---|---|\n"
        "| Python | 6 years |\n\n"
        "```yaml\n"
        "final_decision: Apply\n"
        "```\n\n"
        "Posting: [Acme careers](https://acme.example/jobs/1?a=1&b=2) · "
        "[report](reports/001-acme.md) · <https://acme.example/x> · "
        "[mail](mailto:jobs@acme.example) · [top](#acme)\n"
    )

    def _render(self, tmp_path, text):
        f = tmp_path / "r.md"
        f.write_text(text, encoding="utf-8")
        return data.render_report_html(f)

    @pytest.fixture(autouse=True)
    def _needs_markdown(self):
        pytest.importorskip("markdown")

    @pytest.mark.parametrize("raw, shown", [
        ("<script>alert(1)</script>", "&lt;script&gt;alert(1)&lt;/script&gt;"),
        ("<img src=x onerror=alert(1)>", "&lt;img src=x onerror=alert(1)&gt;"),
        ("Some <b>bold</b> words.", "Some &lt;b&gt;bold&lt;/b&gt; words."),
        ("| a |\n|---|\n| <iframe src=x></iframe> |", "&lt;iframe src=x&gt;&lt;/iframe&gt;"),
    ])
    def test_raw_html_comes_out_as_text(self, tmp_path, raw, shown):
        html = self._render(tmp_path, f"# R\n\n{raw}\n")
        assert shown in html
        assert not re.search(r"<(script|img|b|iframe)\b", html)

    @pytest.mark.parametrize("link", [
        "[x](javascript:alert(1))",
        "[x](JavaScript:alert(1))",
        "[x]( javascript:alert(1))",
        # An entity in an attribute reaches the page as one, and the browser
        # decodes it: these are `javascript:` by the time anything follows them.
        "[x](&#106;avascript:alert(1))",
        "[x](javascript&colon;alert(1))",
        "[x](java&#9;script:alert(1))",
        "[x](vbscript:msgbox(1))",
        "[x][r]\n\n[r]: javascript:alert(1)",
    ])
    def test_a_script_link_keeps_its_text_and_loses_its_url(self, tmp_path, link):
        html = self._render(tmp_path, f"# R\n\n{link}\n")
        assert "<a>x</a>" in html
        assert "href" not in html

    @pytest.mark.parametrize("image", [
        "![d](data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==)",
        "![d](javascript:alert(1))",
    ])
    def test_an_unsafe_image_loses_its_url(self, tmp_path, image):
        html = self._render(tmp_path, f"# R\n\n{image}\n")
        assert '<img alt="d"' in html
        assert "src=" not in html

    def test_a_normal_report_renders_as_before(self, tmp_path):
        """Byte for byte what plain Python-Markdown with the same extensions
        made of it before the HTML was made inert: headings, a table, a fenced
        block, and every link that is http(s), mailto, relative or an anchor."""
        import markdown
        before = markdown.markdown(self.NORMAL, extensions=["tables", "fenced_code"])
        html = self._render(tmp_path, self.NORMAL)
        assert html == before
        for href in ('href="https://acme.example/jobs/1?a=1&amp;b=2"',
                     'href="reports/001-acme.md"', 'href="https://acme.example/x"',
                     'href="mailto:jobs@acme.example"', 'href="#acme"'):
            assert href in html
        assert "<table>" in html and "<pre><code" in html and "<h2>" in html

    def test_an_autolinked_address_keeps_its_mailto(self, tmp_path):
        # Python-Markdown writes an autolinked address as entities, through a
        # placeholder for "&" — still mailto: once the browser decodes it.
        html = self._render(tmp_path, "# R\n\n<jobs@acme.example>\n")
        assert 'href="&#109;&#97;&#105;&#108;&#116;&#111;&#58;' in html

    def test_renamed_raw_html_processors_fall_back_to_escaped_text(self, tmp_path, monkeypatch):
        """A release that renamed what this removes must not render the report
        with its raw HTML live: it falls back to the escaped <pre> block."""
        import markdown.util
        real = markdown.util.Registry.deregister

        def deregister(self, name, strict=True):
            if name == "html_block":
                raise ValueError(f'No item named "{name}" exists.')
            return real(self, name, strict)

        monkeypatch.setattr(markdown.util.Registry, "deregister", deregister)
        html = self._render(tmp_path, "# R\n\n<script>alert(1)</script>\n")
        assert html == "<pre># R\n\n&lt;script&gt;alert(1)&lt;/script&gt;\n</pre>"


class TestEasyApplyTag:
    """parse_applications tags each row easy_apply=True iff its Notes URL is in
    the sibling easy-apply-urls.txt — gates the Indeed SmartApply apply button."""

    APPS = (
        "# Applications Tracker\n\n"
        "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
        "| 1 | 2026-05-27 | Acme | Eng | 4.2/5 | Evaluated | ❌ | [001](reports/001.md) | APPLY https://www.indeed.com/viewjob?jk=aaa |\n"
        "| 2 | 2026-05-27 | Globex | Eng | 3.0/5 | Evaluated | ❌ | [002](reports/002.md) | APPLY https://www.indeed.com/viewjob?jk=bbb |\n"
    )

    def _write(self, tmp_path, urls=None):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        apps = data_dir / "applications.md"
        apps.write_text(self.APPS, encoding="utf-8")
        if urls is not None:
            (data_dir / "easy-apply-urls.txt").write_text("\n".join(urls) + "\n", encoding="utf-8")
        return apps

    def test_url_in_set_tagged_true_others_false(self, tmp_path):
        apps = self._write(tmp_path, ["https://www.indeed.com/viewjob?jk=aaa"])
        by_co = {r["company"]: r for r in data.parse_applications(apps)}
        assert by_co["Acme"]["easy_apply"] is True
        assert by_co["Globex"]["easy_apply"] is False

    def test_missing_file_all_false(self, tmp_path):
        apps = self._write(tmp_path, urls=None)
        assert all(r["easy_apply"] is False for r in data.parse_applications(apps))


class TestReportLinkNormalization:
    """merge-tracker.mjs now rewrites the Report link relative to the tracker
    FILE, and the pipeline seeds the tracker at career-ops/data/applications.md
    — so a link written as `reports/042-x.md` comes back as `../reports/042-x.md`.
    Consumers resolve `report_path` as `career_ops / report_path`, which the
    ascent escapes; `read_text` returns "" on the miss, so tailoring and cover
    letters silently drop the evaluation report's proof points. Both shapes
    coexist in one file, since the older merge-tracker copied the cell verbatim."""

    def _tracker(self, tmp_path, link):
        p = tmp_path / "applications.md"
        p.write_text(
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|---|---|---|---|---|---|---|---|\n"
            f"| 1 | 2026-08-25 | Acme | SWE | 4.5/5 | Evaluated | null | {link} | n |\n",
            encoding="utf-8")
        return p

    def test_ascent_is_stripped(self, tmp_path):
        row = data.parse_applications(
            self._tracker(tmp_path, "[001](../reports/001-acme.md)"))[0]
        assert row["report_path"] == "reports/001-acme.md"
        assert row["report_num"] == "001"

    def test_plain_path_unchanged(self, tmp_path):
        row = data.parse_applications(
            self._tracker(tmp_path, "[001](reports/001-acme.md)"))[0]
        assert row["report_path"] == "reports/001-acme.md"

    def test_resolves_under_career_ops(self, tmp_path):
        """The property that actually matters to the three consumers."""
        career_ops = tmp_path / "career-ops"
        (career_ops / "reports").mkdir(parents=True)
        (career_ops / "reports" / "001-acme.md").write_text("body", encoding="utf-8")
        row = data.parse_applications(
            self._tracker(tmp_path, "[001](../reports/001-acme.md)"))[0]
        assert (career_ops / row["report_path"]).exists()


class TestViaColumnLayout:
    """career-ops supports an optional `Via` column (the agency a role comes
    through) after Company, migrated in with `merge-tracker.mjs --migrate-via`.
    Read positionally, the extra cell puts the agency where Role should be — and
    company::role is the key bridge dedup, handoff's role_key and the tailored
    role all run on."""

    VIA = (
        "| # | Date | Company | Via | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|---|---|---|---|---|---|---|---|---|\n"
        "| 1 | 2026-08-25 | Acme Corp | Robert Half | Senior Software Engineer "
        "| 4.5/5 | Applied | null | [001](../reports/001-a.md) | fintech |\n"
    )

    def test_role_is_the_role_not_the_agency(self, tmp_path):
        p = tmp_path / "applications.md"; p.write_text(self.VIA, encoding="utf-8")
        row = data.parse_applications(p)[0]
        assert row["company"] == "Acme Corp"
        assert row["role"] == "Senior Software Engineer"
        assert row["via"] == "Robert Half"

    def test_remaining_columns_still_land(self, tmp_path):
        p = tmp_path / "applications.md"; p.write_text(self.VIA, encoding="utf-8")
        row = data.parse_applications(p)[0]
        assert row["score"] == "4.5/5"
        assert row["status_canonical"] == "Applied"
        assert row["report_num"] == "001"
        assert row["notes"] == "fintech"

    def test_identity_lookup_reads_the_role_column(self, tmp_path):
        assert _num_by_identity(self.VIA, "Acme Corp", "Senior Software Engineer") == "1"

    def test_canonical_layout_is_unaffected(self, tmp_path):
        p = tmp_path / "applications.md"
        p.write_text(
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|---|---|---|---|---|---|---|---|\n"
            "| 7 | 2026-08-25 | Initech | SRE | 4.0/5 | Evaluada | null "
            "| [007](reports/007-i.md) | x |\n", encoding="utf-8")
        row = data.parse_applications(p)[0]
        assert (row["company"], row["role"]) == ("Initech", "SRE")
        assert row["status_canonical"] == "Evaluated"


class TestHiredStatus:
    """`Hired` is career-ops' 9th canonical state. An unrecognized status is not
    inert in the UI: the board falls back to Evaluated, so a landed job rendered
    in the Evaluated column and the report pane pre-selected Evaluated for it."""

    def test_hired_is_canonical(self):
        assert "Hired" in data.CANONICAL_STATES
        assert data.canonical_status("Hired") == "Hired"

    @pytest.mark.parametrize("alias,expected", [
        ("accepted", "Hired"), ("contratado", "Hired"),
        ("geo blocker", "SKIP"), ("reddedildi", "Rejected"),
        ("mülakat", "Interview"), ("teklif", "Offer"),
        ("evaluada", "Evaluated"),
    ])
    def test_states_yml_aliases(self, alias, expected):
        assert data.canonical_status(alias) == expected

    @staticmethod
    def _js_line(name):
        js = (Path(__file__).resolve().parent.parent
              / "pipeline" / "app" / "static" / "app.js").read_text(encoding="utf-8")
        return next(l for l in js.splitlines()
                    if l.startswith(f"const {name}") or l.startswith(f"let {name}"))

    @classmethod
    def _js_list(cls, name):
        return re.findall(r'"([^"]+)"', cls._js_line(name))

    def test_js_seed_matches_the_python_fallback(self):
        """app.js's STATES is a first-paint SEED — /api/capabilities replaces it
        at boot from career-ops' states.yml, so a new upstream state no longer
        needs a code change. The seed must still match the Python fallback, or
        the pre-boot board and the server disagree about what is draggable."""
        assert self._js_list("STATES") == data.CANONICAL_STATES

    def test_js_score_lines_match_the_evaluator_bands(self):
        """The board's score pill colours follow the evaluator's two lines (#208).
        app.js seeds them for first paint and /api/capabilities replaces them,
        so the seed must equal the Python constants or the pre-boot board
        colours a 3.9 as "worth applying"."""
        from pipeline._batch_common import APPLY_MIN_SCORE, SKIP_BELOW
        seed = dict(re.findall(r"(\w+):\s*([0-9.]+)", self._js_line("SCORE_LINES")))
        assert {k: float(v) for k, v in seed.items()} == {"apply": APPLY_MIN_SCORE, "skip": SKIP_BELOW}

    def test_states_are_read_from_career_ops(self, tmp_path, monkeypatch):
        """The vocabulary comes from the file career-ops ships, not a copy."""
        (tmp_path / "templates").mkdir()
        (tmp_path / "templates" / "states.yml").write_text(
            "states:\n"
            "  - id: evaluated\n    label: Evaluated\n    aliases: [evaluada]\n"
            "  - id: shortlisted\n    label: Shortlisted\n    aliases: [preseleccionado]\n",
            encoding="utf-8")
        monkeypatch.setenv("CAREER_OPS_PATH", str(tmp_path))
        _reset_contract_cache()
        try:
            states = data.canonical_states()
            # Upstream's labels lead...
            assert states[:2] == ["Evaluated", "Shortlisted"]
            assert data.canonical_status("preseleccionado") == "Shortlisted"
            # ...but ours survive underneath. canonical_status can still return a
            # baked label through a baked alias, and every consumer comparing
            # against a literal ("Evaluated" in handoff, "Discarded" in the push)
            # would otherwise be testing against a vocabulary this list no longer
            # contains — server.py would 400 the status handoff itself writes.
            assert set(data.CANONICAL_STATES) <= set(states)
            assert data.canonical_status("monitor") in states
        finally:
            _reset_contract_cache()

    def test_unreadable_states_file_falls_back(self, tmp_path, monkeypatch):
        """career-ops is not always present — `run-ui.sh --data` points the UI at
        an extracted artifact with no checkout. A missing or malformed file must
        leave the baked vocabulary in force, never an empty one."""
        monkeypatch.setenv("CAREER_OPS_PATH", str(tmp_path / "nope"))
        _reset_contract_cache()
        try:
            assert data.canonical_states() == data.CANONICAL_STATES
            assert data.canonical_status("Hired") == "Hired"
        finally:
            _reset_contract_cache()

    def test_actioned_statuses_are_all_canonical(self):
        """The hide-by-default set is UI policy, not a mirror — it deliberately
        omits Offer, which career-ops marks terminal but which still needs
        action here. It must still name only states that exist, or it silently
        hides nothing."""
        assert set(self._js_list("ACTIONED_STATUSES")) <= set(data.CANONICAL_STATES)


class TestLayoutEdgeCases:
    """Cases the header-mapping rule got wrong when it first landed."""

    VIA_HEADER = ("| # | Date | Company | Via | Role | Score | Status | PDF | Report | Notes |\n"
                  "|---|---|---|---|---|---|---|---|---|---|\n"
                  "| 1 | 2026-08-25 | Acme | Robert Half | SWE | 4.5/5 | Applied | null "
                  "| [1](reports/1.md) | x |\n")

    def test_header_found_below_an_unrelated_table(self, tmp_path):
        """A tracker file may open with some other table. Judging only the first
        table row met there falls back to the positional order, which against a
        Via layout is the off-by-one the mapping exists to prevent."""
        p = tmp_path / "applications.md"
        p.write_text("# Tracker\n\n| Legend | Meaning |\n|---|---|\n| OK | done |\n\n"
                     + self.VIA_HEADER, encoding="utf-8")
        row = data.parse_applications(p)[0]
        assert (row["company"], row["role"]) == ("Acme", "SWE")

    def test_layout_without_a_report_column_does_not_crash(self, tmp_path):
        """detect_columns requires only num/company/role/score/status (career-ops'
        own set), so a Report-less header is reachable — and _realign_cells
        anchors on the Report cell. It must decline, not raise: the exception
        took the whole parse down, blanking the UI board."""
        p = tmp_path / "applications.md"
        p.write_text("| # | Date | Company | Role | Score | Status |\n|---|---|---|---|---|---|\n"
                     "| 1 | 2026-08-25 | Acme | Eng | Manager | 4.0/5 | Evaluated |\n",
                     encoding="utf-8")
        assert len(data.parse_applications(p)) == 1

    def test_reconcile_emits_rows_in_the_cloud_layout(self):
        """Local-only rows are appended to the CLOUD tracker, so they must match
        its width. A canonical 9-cell row in a 10-column Via table is short, and
        the next parse drops it — losing the offline evaluation entirely."""
        cloud = self.VIA_HEADER
        local = cloud + ("| 2 | 2026-08-25 | Initech | — | SRE | 4.0/5 | Evaluated | null "
                         "| [2](reports/2.md) | y |\n")
        merged, _ = data.reconcile_trackers(cloud, local, set(), set())
        rows = data.parse_applications_text(merged)
        assert [r["role"] for r in rows] == ["SWE", "SRE"]

    def test_identity_lookup_returns_the_num_column(self):
        """The returned value is dispatched to edit-tracker.yml as the cloud row
        key, and detect_columns imposes no column ORDER — so cell 0 is not
        necessarily `#`."""
        md = ("| Date | # | Company | Role | Score | Status | Report |\n"
              "|---|---|---|---|---|---|---|\n"
              "| 2026-08-25 | 7 | Acme | SWE | 4.5/5 | Applied | [7](reports/7.md) |\n")
        assert _num_by_identity(md, "Acme", "SWE") == "7"


class TestHeaderAliasesComeFromCareerOps:
    """The alias table ships as data (tracker-aliases.json). A hand mirror of it
    was wrong the day it was written — missing `location` and `materials`, and
    inventing Spanish spellings career-ops never emits."""

    def test_aliases_are_read_from_the_checkout(self, tmp_path, monkeypatch):
        (tmp_path / "tracker-aliases.json").write_text(
            '{"#": "num", "company": "company", "puesto": "role", '
            '"score": "score", "estado": "status", "materials": "pdf"}',
            encoding="utf-8")
        monkeypatch.setenv("CAREER_OPS_PATH", str(tmp_path))
        _reset_contract_cache()
        try:
            aliases = tracker_layout.header_aliases()
            assert aliases["materials"] == "pdf"
            assert aliases["puesto"] == "role"
            # Ours survives the union — the pipeline writes a url column
            # upstream has no reason to name.
            assert aliases["report"] == "report"
        finally:
            _reset_contract_cache()

    def test_missing_checkout_falls_back(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CAREER_OPS_PATH", str(tmp_path / "nope"))
        _reset_contract_cache()
        try:
            assert tracker_layout.header_aliases()["#"] == "num"
        finally:
            _reset_contract_cache()


class TestExtractUrl:
    """The posting URL of a Notes cell is the first URL of its NEWEST
    evaluation (#163). merge-tracker keeps a row's existing Notes first and
    appends `Re-eval DATE (a→b): {new notes}`; the older script led with the
    marker. Under both, the live posting after a re-post sits after the last
    marker — the first URL sent the re-check back to the dead one."""

    def test_first_url_when_never_re_evaluated(self):
        assert data.extract_url("req 5 — https://a/1 — APPLY. see https://b/2") == "https://a/1"

    def test_newest_evaluations_url_under_merge_trackers_notes_merge(self):
        notes = ("https://a/old — APPLY — Closed 2026-09-06 (liveness re-check: HTTP 404). "
                 "Re-eval 2026-09-08 (4.1→4.7): req 5 — https://a/new — APPLY")
        assert data.extract_url(notes) == "https://a/new"

    def test_last_of_several_re_evals_wins(self):
        notes = ("https://a/1 — x. Re-eval 2026-09-05 (4.1→3.8) — Superseded report [170] (was 4.1/5): "
                 "https://a/2 — y. Re-eval 2026-09-06 (3.8→4.7): https://a/3 — z")
        assert data.extract_url(notes) == "https://a/3"

    def test_older_marker_leading_shape(self):
        assert data.extract_url("Re-eval 2026-09-08 (4→4.7). https://a/new — APPLY") == "https://a/new"

    def test_re_eval_clause_without_a_url_falls_back_to_the_first(self):
        # Upstream elides incoming notes that repeat an existing clause — the
        # marker alone means "same posting, evaluated again".
        assert data.extract_url("https://a/1 — APPLY. Re-eval 2026-09-08 (4→4.7)") == "https://a/1"

    def test_trailing_punctuation_stripped(self):
        assert data.extract_url("(see https://a/1).") == "https://a/1"

    def test_none_and_empty(self):
        assert data.extract_url("") == "" and data.extract_url(None) == ""

    def test_newest_evaluation_url_is_the_half_without_the_fallback(self):
        """What the #190 backfill asks: does the newest evaluation name a
        posting of its own? Where it does not, `extract_url`'s answer is an
        older evaluation's."""
        assert data.newest_evaluation_url("https://a/1 — APPLY. Re-eval 2026-09-08 (4→4.7)") == ""
        assert data.newest_evaluation_url(
            "https://a/1. Re-eval 2026-09-08 (4→4.7): https://a/2.") == "https://a/2"
        assert data.newest_evaluation_url("https://a/1 — APPLY") == "https://a/1"   # no marker
        assert data.newest_evaluation_url("") == "" and data.newest_evaluation_url(None) == ""


class TestAppendNoteInText:
    """The row editor behind set_status_in_text can append to Notes in the same
    line-level edit — how the re-check marks its Discards (#163)."""

    APPS = TestSetStatusInText.APPS

    def test_appends_with_the_pipelines_separator(self):
        out = data.append_note_in_text(self.APPS, "2", "Closed 2026-09-06 (liveness re-check: HTTP 404)")
        assert _row_cells(out, "2")[9] == "maybe — Closed 2026-09-06 (liveness re-check: HTTP 404)"
        assert _row_cells(out, "1")[9] == "apply now"                  # other rows untouched

    def test_empty_notes_cell_gets_just_the_note(self):
        out = data.append_note_in_text(self.APPS.replace("| maybe |", "|  |"), "2", "note")
        assert _row_cells(out, "2")[9] == "note"

    def test_unknown_num_unchanged(self):
        assert data.append_note_in_text(self.APPS, "999", "note") == self.APPS

    def test_a_note_already_a_clause_is_not_appended_unless_asked(self):
        assert data.append_note_in_text(self.APPS, "2", "maybe") == self.APPS
        out = data.append_note_in_text(self.APPS, "2", "maybe", dedupe=False)
        assert _row_cells(out, "2")[9] == "maybe — maybe"

    # An untouched row holding separators `splitlines()` breaks on — U+2028, a
    # form feed, U+0085 — and a trailing blank line.
    ODD = APPS.replace("| apply now |", "| apply now\x0c\u0085 |") + "\n"

    @pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["lf", "crlf"])
    def test_an_edit_changes_only_its_row(self, eol):
        """Split on "\\n" alone: `splitlines()` rejoined with "\\n" turned each
        separator into a line break that cut its row in two, a "\\r\\n" file
        into "\\n" and dropped the trailing blank line — on every edit of ANY
        row, a status write's included."""
        text = self.ODD.replace("\n", eol)
        assert data.append_note_in_text(text, "2", "n") == text.replace("| maybe |", "| maybe — n |")
        assert data.set_status_in_text(text, "2", "Applied") == text.replace(
            "| Evaluated | ❌ | [002]", "| Applied | ❌ | [002]")

    def test_a_row_not_found_changes_no_byte_and_counts_nothing(self):
        """A Push of a number the tracker lacks: the normalisation used to make
        the text differ, which `apply_cloud_overrides` counted as applied."""
        text = self.ODD.replace("\n", "\r\n")
        assert data.append_note_in_text(text, "999", "note") == text
        assert data.apply_cloud_overrides(text, {"999": "Applied"}) == (text, 0)

    def test_status_and_note_in_one_edit(self):
        out = data._edit_row_cells(self.APPS, "2", status="Discarded", note="n")
        cells = _row_cells(out, "2")
        assert cells[6] == "Discarded" and cells[9] == "maybe — n"

    def test_anchors_on_the_report_cell_when_a_pipe_shifted_the_row(self):
        # "Eng | Remote" split the Role cell: Status AND Notes sit one to the right.
        row = "| 3 | 2026-05-27 | Initech | Eng | Remote | 4.0/5 | Evaluated | ❌ | [003](reports/003-z.md) | note |\n"
        out = data._edit_row_cells(self.APPS + row, "3", status="Discarded", note="n")
        cells = _row_cells(out, "3")
        assert cells[7] == "Discarded" and cells[10] == "note — n"

    def test_record_status_changes_writes_the_note_in_the_same_write(self, tmp_path):
        apps = tmp_path / "applications.md"
        apps.write_text(self.APPS, encoding="utf-8")
        data.record_status_changes(apps, [("2", "Discarded", "Globex", "Dev")],
                                   notes={"2": "Closed 2026-09-06 (liveness re-check: HTTP 404)"})
        cells = _row_cells(apps.read_text(encoding="utf-8"), "2")
        assert cells[6] == "Discarded"
        assert cells[9] == "maybe — Closed 2026-09-06 (liveness re-check: HTTP 404)"


class TestAreaDerivation:
    """#180: `area` is derived in the tracker parser for the same reason
    `easy_apply` is — it is a per-row fact every ranker needs (the digest, the
    work-order, the UI's own table and Kanban), and deriving it once here is what
    stops each of them growing its own copy of the rule."""

    HEADER = ("| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
              "|---|------|---------|------|-------|--------|-----|--------|-------|\n")

    def _text(self, *notes):
        rows = "".join(
            f"| {i} | 2026-09-14 | Co{i} | Role | 4.5/5 | Evaluated |  |  | {n} |\n"
            for i, n in enumerate(notes, start=1))
        return self.HEADER + rows

    def test_a_marked_row_outside_the_area_is_labelled(self):
        rows = data.parse_applications_text(
            self._text("https://x.example/1 — Work location: On-site Chicago, IL — APPLY"),
            commutable=["Dallas, TX"])
        assert rows[0]["area"] == "On-site Chicago, IL"

    @pytest.mark.parametrize("notes", [
        "https://x.example/1 — Work location: On-site Dallas, TX — APPLY",   # in area
        "https://x.example/1 — Work location: Hybrid Fort Worth, TX — APPLY",  # same state
        "https://x.example/1 — Work location: Remote — APPLY",               # remote
        "https://x.example/1 — APPLY",                                        # pre-#180 row
    ])
    def test_reachable_and_unmarked_rows_are_not_labelled(self, notes):
        rows = data.parse_applications_text(self._text(notes), commutable=["Dallas, TX"])
        assert rows[0]["area"] == ""

    def test_no_commutable_area_labels_nothing(self):
        """An unreadable or missing search config must leave the queue exactly as
        it was, not demote everything."""
        rows = data.parse_applications_text(
            self._text("https://x.example/1 — Work location: On-site Chicago, IL — APPLY"),
            commutable=())
        assert rows[0]["area"] == ""

    def test_the_verdict_follows_the_area_in_effect(self):
        """The row stores the FACT, so widening the search re-judges it with
        nothing re-evaluated — which a frozen verdict could not do."""
        text = self._text("https://x.example/1 — Work location: On-site Chicago, IL — APPLY")
        assert data.parse_applications_text(text, commutable=["Dallas, TX"])[0]["area"]
        assert not data.parse_applications_text(
            text, commutable=["Dallas, TX", "Chicago, IL"])[0]["area"]


class TestSkipDecidedDerivation:
    """#183: `skip_decided` is derived in the tracker parsers beside `area` and
    `easy_apply`, from the row's own `Decision: Skip` mark, so the work-order,
    the selector, the digest and the UI read one field instead of each opening
    the report."""

    HEADER = TestAreaDerivation.HEADER
    SKIP = "https://x.example/1 — Work location: On-site Dallas, TX — Decision: Skip — SKIP weak"
    _text = TestAreaDerivation._text

    def test_the_text_parser_sets_it(self):
        rows = data.parse_applications_text(self._text(self.SKIP, "https://x.example/2 — APPLY"))
        assert [r["skip_decided"] for r in rows] == [True, False]

    def test_the_file_parser_sets_it(self, tmp_path):
        apps = tmp_path / "data" / "applications.md"
        apps.parent.mkdir()
        apps.write_text(self._text(self.SKIP), encoding="utf-8")
        assert data.parse_applications(apps, commutable=())[0]["skip_decided"] is True

    def test_the_tracker_additions_fallback_sets_it(self, tmp_path):
        d = tmp_path / "batch" / "tracker-additions"
        d.mkdir(parents=True)
        (d / "1.tsv").write_text(
            f"1\t2026-11-20\tInitech\tEng\tEvaluada\t2.6/5\tnull\t[1](reports/1.md)\t{self.SKIP}\n"
            f"2\t2026-11-20\tGlobex\tEng\tEvaluada\t4.4/5\tnull\t[2](reports/2.md)\tAPPLY\n",
            encoding="utf-8")
        by_co = {r["company"]: r["skip_decided"] for r in data.parse_tracker_additions(d)}
        assert by_co == {"Initech": True, "Globex": False}

    def test_a_status_set_by_hand_on_a_skip_row_carries_the_lift(self):
        """The person overruling the model, through the channel the Closed-mark
        case already uses — and only on a row whose newest mark is the Skip."""
        assert data.by_hand_note_for(self.SKIP, "Evaluated", "2026-11-23") == \
            "Set Evaluated 2026-11-23 (by hand)"
        assert data.by_hand_note_for(f"{self.SKIP} — Set Interview 2026-11-23 (by hand)",
                                     "Evaluated", "2026-11-24") == ""
        assert data.by_hand_note_for("https://x.example/2 — APPLY", "Applied", "2026-11-23") == ""


class TestUiRanksOutOfAreaLast:
    """The UI is the surface a person has open while triaging, and it ranked the
    same queue independently — so #180 survived there after both other surfaces
    were fixed. The comparator must consult `area` BEFORE the chosen sort column:
    the demotion is not one ordering among several, it is whether the role is
    takeable at all."""

    @staticmethod
    def _js():
        return (Path(__file__).resolve().parent.parent
                / "pipeline" / "app" / "static" / "app.js").read_text(encoding="utf-8")

    def test_the_comparator_sinks_out_of_area_rows_first(self):
        js = self._js()
        body = js[js.index("rows.sort("):js.index("return rows;")]
        assert body.index("gated(a)") < body.index("a[sortKey]"), \
            "the out-of-area test must run before the chosen sort column"

    def test_the_verdict_is_scoped_to_rows_still_in_the_queue(self):
        """It answers "should I open this next", not "what is true about this row
        forever" — so a role someone applied to keeps its place and loses the
        tag, the way the digest and the work-order scope themselves to Evaluated.
        Both the comparator and the label go through the same predicate, or the
        Kanban would re-order an Applied column by a rule it no longer shows."""
        js = self._js()
        gate = js[js.index("function gated(j)"):]
        gate = gate[:gate.index("}")]
        assert "j.area" in gate and 'status_canonical === "Evaluated"' in gate
        # ...and nothing reads `.area` raw to decide placement or labelling.
        body = js[js.index("rows.sort("):js.index("return rows;")]
        assert "a.area" not in body and "b.area" not in body
        tag = js[js.index("function areaTag(j)"):]
        assert tag[:tag.index("return")].count("gated(j)") == 1

    def test_both_views_render_the_label(self):
        """The table and the Kanban card — the Kanban especially, since that is
        the view in #180's own description."""
        js = self._js()
        assert "function areaTag(j)" in js
        calls = [l for l in js.splitlines()
                 if "areaTag(j)" in l and not l.strip().startswith("function")]
        assert len(calls) == 2, calls
        # One in the table row, one on the Kanban card.
        assert any("<td" in l for l in calls) and any("card-role" in l for l in calls)


class TestSelectorRanksOutOfAreaLast:
    """`role_select.select` is the surface that decides what gets money spent on
    it — an LLM call and a cached file per role in cover_letters, a rendered PDF
    each on the bulk tailoring path. Ranking on score alone spent a capped run's
    whole budget on roles the work-order simultaneously tells the agent not to
    submit."""

    HEADER = ("| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
              "|---|------|---------|------|-------|--------|-----|--------|-------|\n")

    def _tracker(self, tmp_path):
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(
            self.HEADER
            + ("| 1 | 2026-09-14 | UCAN | Coordinator | 4.8/5 | Evaluated |  |  | "
               "https://x.example/1 — Work location: On-site Chicago, IL — APPLY |\n")
            + ("| 2 | 2026-09-14 | Metrocare | Coordinator | 4.1/5 | Evaluated |  |  | "
               "https://x.example/2 — Work location: On-site Dallas, TX — APPLY |\n"),
            encoding="utf-8")
        cfg = tmp_path / "search.yml"
        cfg.write_text("searches:\n  - location: Dallas, TX\n", encoding="utf-8")
        return co, cfg

    def test_a_capped_run_spends_on_the_reachable_role_first(self, tmp_path, monkeypatch):
        from pipeline import role_select
        co, cfg = self._tracker(tmp_path)
        monkeypatch.setenv("SEARCH_CONFIG", str(cfg))
        jobs = role_select.select(co, min_score=4.0, limit=1)
        assert [j.company for j in jobs] == ["Metrocare"]

    def test_the_out_of_area_role_is_kept_and_labelled(self, tmp_path, monkeypatch):
        """Demoted, not dropped — someone may genuinely relocate."""
        from pipeline import role_select
        co, cfg = self._tracker(tmp_path)
        monkeypatch.setenv("SEARCH_CONFIG", str(cfg))
        jobs = role_select.select(co, min_score=4.0)
        assert [j.company for j in jobs] == ["Metrocare", "UCAN"]
        assert jobs[1].area == "On-site Chicago, IL" and jobs[1].score == 4.8


class TestSelectorExcludesASkip:
    """#183: the selector spends — an LLM call per cover letter, a rendered PDF
    per tailored résumé — so a role the evaluator decided to Skip is not
    returned at all, however it scored, until a person overrules it."""

    HEADER = TestSelectorRanksOutOfAreaLast.HEADER

    def _tracker(self, tmp_path, skip_notes):
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        (co / "data" / "applications.md").write_text(
            self.HEADER
            + f"| 1 | 2026-11-20 | Initech | Analyst | 4.6/5 | Evaluated |  |  | {skip_notes} |\n"
            + ("| 2 | 2026-11-20 | Globex | Analyst | 4.1/5 | Evaluated |  |  | "
               "https://x.example/2 — APPLY |\n"),
            encoding="utf-8")
        return co

    def test_a_skip_is_not_selected(self, tmp_path):
        from pipeline import role_select
        co = self._tracker(tmp_path, "https://x.example/1 — Decision: Skip — SKIP")
        assert [j.company for j in role_select.select(co, min_score=4.0)] == ["Globex"]

    def test_a_lifted_skip_is(self, tmp_path):
        from pipeline import role_select
        co = self._tracker(tmp_path, "https://x.example/1 — Decision: Skip — SKIP — "
                                     "Set Evaluated 2026-11-23 (by hand)")
        assert [j.company for j in role_select.select(co, min_score=4.0)] == ["Initech", "Globex"]


class TestUiTagsAnEvaluatorSkip:
    """#183: the UI SHOWS a Skip-decided role — the board is where the person
    sees why the work-order left it out and can overrule it — tagged, and only
    while it is still Evaluated, for the area tag's reason."""

    _js = staticmethod(TestUiRanksOutOfAreaLast._js)

    def test_both_views_render_the_tag(self):
        js = self._js()
        calls = [l for l in js.splitlines()
                 if "skipTag(j)" in l and not l.strip().startswith("function")]
        assert len(calls) == 2, calls
        assert any("<td" in l for l in calls) and any("card-role" in l for l in calls)

    def test_it_is_scoped_to_evaluated_rows(self):
        js = self._js()
        tag = js[js.index("function skipTag(j)"):]
        assert tag[:tag.index("return")].count("skipTagged(j)") == 1
        helper = js[js.index("function skipTagged(j)"):]
        body = helper[:helper.index("}")]
        assert "j.skip_decided" in body and 'status_canonical === "Evaluated"' in body

    def test_both_write_paths_let_the_lift_through(self):
        """The lift is a status WRITE (the server appends the by-hand mark), and
        a tagged row is always Evaluated, so a write path that drops a write of
        the status the row already has can never lift it — which is what both
        did while the tag's tooltip said setting the status would."""
        js = self._js()
        drop = js[js.index("function wireColumnDrop(col)"):js.index("async function changeStatus(")]
        assert "job.status_canonical === newStatus && !skipTagged(job)" in drop
        picker = js[js.index('els.reportStatus.addEventListener("change"'):]
        picker = picker[:picker.index("});")]
        assert "selectedJob.status_canonical === newStatus && !skipTagged(selectedJob)" in picker
        tag = js[js.index("function skipTag(j)"):js.index("function makeCard(j)")]
        assert "drop this card on" in tag and "Evaluated again" in tag
        # The write is the lift, so the card loses its tag at once.
        change = js[js.index("async function changeStatus("):js.index("function updatePushButton(")]
        assert "if (job.skip_decided) job.skip_decided = false;" in change

    def test_it_does_not_reorder_or_hide_the_row(self):
        """Shown, not hidden or sunk: neither the filter nor the comparator reads it."""
        js = self._js()
        body = js[js.index("let rows = JOBS.filter("):js.index("return rows;")]
        assert "skip_decided" not in body
