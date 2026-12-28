"""Tests for pipeline/bridge.py"""

import csv
from datetime import date, timedelta
from pathlib import Path

import pytest

from pipeline import bridge as bridge_mod


class TestLoadSeenUrls:
    """Test bridge.load_seen_urls function."""

    def test_load_seen_urls_from_scan_history(self, career_ops_dir):
        """Load URLs from scan-history.tsv."""
        hist = career_ops_dir / "data" / "scan-history.tsv"
        hist.parent.mkdir(parents=True, exist_ok=True)
        hist.write_text(
            "url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n"
            "https://job1.com\t2026-05-01\tjobspy\tengineer\tacme\tadded\n"
            "https://job2.com\t2026-05-02\tjobspy\tdeveloper\tglobex\tadded\n"
        )

        result = bridge_mod.load_seen_urls(career_ops_dir)
        assert "https://job1.com" in result
        assert "https://job2.com" in result

    def test_load_seen_urls_from_pipeline_md(self, career_ops_dir):
        """Load URLs from pipeline.md."""
        pipeline = career_ops_dir / "data" / "pipeline.md"
        pipeline.parent.mkdir(parents=True, exist_ok=True)
        pipeline.write_text(
            "# Pipeline\n\n"
            "## Pendientes\n"
            "- [ ] https://job1.com | acme | engineer\n"
            "- [x] https://job2.com | globex | developer\n"
        )

        result = bridge_mod.load_seen_urls(career_ops_dir)
        assert "https://job1.com" in result
        assert "https://job2.com" in result

    def test_load_seen_urls_from_applications_md(self, career_ops_dir):
        """Load URLs from applications.md."""
        applications = career_ops_dir / "data" / "applications.md"
        applications.parent.mkdir(parents=True, exist_ok=True)
        applications.write_text(
            "# Applications\n\n"
            "| # | Date | Company | Role | URL | Status |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
            "| 1 | 2026-05-01 | acme | engineer | https://job1.com | applied |\n"
        )

        result = bridge_mod.load_seen_urls(career_ops_dir)
        assert "https://job1.com" in result

    def test_load_seen_urls_all_three_sources_merged(self, career_ops_dir):
        """Load from all three files and merge."""
        hist = career_ops_dir / "data" / "scan-history.tsv"
        hist.parent.mkdir(parents=True, exist_ok=True)
        hist.write_text("url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n"
                        "https://from-history.com\t2026-05-01\tjobspy\tengineer\tacme\tadded\n")

        pipeline = career_ops_dir / "data" / "pipeline.md"
        pipeline.write_text("# Pipeline\n## Pendientes\n- [ ] https://from-pipeline.com | a | b\n")

        applications = career_ops_dir / "data" / "applications.md"
        applications.write_text("# Apps\n| # | Date | Company | Role | URL | Status |\n"
                                "| 1 | 2026-05-01 | a | b | https://from-apps.com | yes |\n")

        result = bridge_mod.load_seen_urls(career_ops_dir)
        assert len(result) >= 3
        assert "https://from-history.com" in result
        assert "https://from-pipeline.com" in result
        assert "https://from-apps.com" in result

    def test_load_seen_urls_no_files_returns_empty(self, career_ops_dir):
        """All files missing returns empty set."""
        result = bridge_mod.load_seen_urls(career_ops_dir)
        assert result == set()

    def test_load_seen_urls_malformed_tsv_line_skipped(self, career_ops_dir):
        """Malformed TSV line (no tab) is skipped gracefully."""
        hist = career_ops_dir / "data" / "scan-history.tsv"
        hist.parent.mkdir(parents=True, exist_ok=True)
        hist.write_text(
            "url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n"
            "https://good.com\t2026-05-01\tjobspy\tengineer\tacme\tadded\n"
            "no-tab-in-this-line\n"
            "https://also-good.com\t2026-05-02\tjobspy\tdev\tglobex\tadded\n"
        )

        result = bridge_mod.load_seen_urls(career_ops_dir)
        # Should have parsed the valid lines, skipped the bad one
        assert "https://good.com" in result
        assert "https://also-good.com" in result


class TestLoadSeenCompanyRoles:
    """Test bridge.load_seen_company_roles function."""

    def test_load_seen_company_roles_parses_table(self, career_ops_dir):
        """Parse company::role from Markdown table."""
        applications = career_ops_dir / "data" / "applications.md"
        applications.parent.mkdir(parents=True, exist_ok=True)
        # Markdown table format expected by the regex: | col1 | col2 | company | role |
        applications.write_text(
            "# Applications\n\n"
            "| Date | ID | acme | engineer |\n"
            "| 2026-05-01 | 1 | globex | developer |\n"
        )

        result = bridge_mod.load_seen_company_roles(career_ops_dir)
        # The regex matches tables with the pattern | any | any | company | role |
        assert len(result) >= 1
        # At least one of the company::role pairs should be found
        assert any("::" in pair for pair in result)

    def test_load_seen_company_roles_case_insensitive(self, career_ops_dir):
        """Company::role keys are lowercased."""
        applications = career_ops_dir / "data" / "applications.md"
        applications.parent.mkdir(parents=True, exist_ok=True)
        applications.write_text(
            "| Date | ID | ACME | Engineer |\n"
        )

        result = bridge_mod.load_seen_company_roles(career_ops_dir)
        assert "acme::engineer" in result

    def test_load_seen_company_roles_skips_header_row(self, career_ops_dir):
        """Header row (company='company') is skipped."""
        applications = career_ops_dir / "data" / "applications.md"
        applications.parent.mkdir(parents=True, exist_ok=True)
        applications.write_text(
            "| # | Date | Company | Role | URL | Status |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
        )

        result = bridge_mod.load_seen_company_roles(career_ops_dir)
        assert "company::role" not in result

    def test_load_seen_company_roles_no_file_returns_empty(self, career_ops_dir):
        """Missing file returns empty set."""
        result = bridge_mod.load_seen_company_roles(career_ops_dir)
        assert result == set()


class TestAppendToPipeline:
    """Test bridge.append_to_pipeline function."""

    def test_append_creates_file_if_not_exists(self, career_ops_dir):
        """Creates pipeline.md with correct structure."""
        offers = [
            {"url": "https://job1.com", "company": "acme", "title": "engineer"}
        ]

        bridge_mod.append_to_pipeline(career_ops_dir, offers)

        pipeline = career_ops_dir / "data" / "pipeline.md"
        assert pipeline.exists()

        content = pipeline.read_text()
        assert "# Pipeline" in content
        assert "## Pendientes" in content
        assert "- [ ] https://job1.com | acme | engineer" in content

    def test_append_inserts_under_existing_pendientes(self, career_ops_dir):
        """Insert under existing ## Pendientes section."""
        pipeline = career_ops_dir / "data" / "pipeline.md"
        pipeline.parent.mkdir(parents=True, exist_ok=True)
        pipeline.write_text(
            "# Pipeline\n\n"
            "## Pendientes\n"
            "- [ ] https://old.com | old_co | old_role\n\n"
            "## Procesadas\n"
            "- [x] https://prev.com | prev_co | prev\n"
        )

        offers = [
            {"url": "https://new.com", "company": "new_co", "title": "new_role"}
        ]
        bridge_mod.append_to_pipeline(career_ops_dir, offers)

        content = pipeline.read_text()
        # New offer should be inserted before Procesadas
        assert "- [ ] https://new.com | new_co | new_role" in content
        lines = content.split("\n")
        old_idx = next(i for i, l in enumerate(lines) if "https://new.com" in l)
        procesadas_idx = next(i for i, l in enumerate(lines) if "## Procesadas" in l)
        assert old_idx < procesadas_idx

    def test_append_creates_pendientes_before_procesadas(self, career_ops_dir):
        """Create ## Pendientes before ## Procesadas when missing."""
        pipeline = career_ops_dir / "data" / "pipeline.md"
        pipeline.parent.mkdir(parents=True, exist_ok=True)
        pipeline.write_text("# Pipeline\n\n## Procesadas\nSome processed items\n")

        offers = [
            {"url": "https://new.com", "company": "new_co", "title": "new_role"}
        ]
        bridge_mod.append_to_pipeline(career_ops_dir, offers)

        content = pipeline.read_text()
        assert "## Pendientes" in content
        lines = content.split("\n")
        pendientes_idx = next(i for i, l in enumerate(lines) if "## Pendientes" in l)
        procesadas_idx = next(i for i, l in enumerate(lines) if "## Procesadas" in l)
        assert pendientes_idx < procesadas_idx

    def test_append_creates_pendientes_at_end_if_no_sections(self, career_ops_dir):
        """Create ## Pendientes at end when no sections exist."""
        pipeline = career_ops_dir / "data" / "pipeline.md"
        pipeline.parent.mkdir(parents=True, exist_ok=True)
        pipeline.write_text("# Pipeline\n\nSome intro text\n")

        offers = [
            {"url": "https://new.com", "company": "new_co", "title": "new_role"}
        ]
        bridge_mod.append_to_pipeline(career_ops_dir, offers)

        content = pipeline.read_text()
        assert "## Pendientes" in content
        assert "- [ ] https://new.com | new_co | new_role" in content

    def test_append_multiple_offers_all_written(self, career_ops_dir):
        """Multiple offers are all written."""
        offers = [
            {"url": "https://job1.com", "company": "a", "title": "x"},
            {"url": "https://job2.com", "company": "b", "title": "y"},
            {"url": "https://job3.com", "company": "c", "title": "z"},
        ]

        bridge_mod.append_to_pipeline(career_ops_dir, offers)

        pipeline = career_ops_dir / "data" / "pipeline.md"
        content = pipeline.read_text()

        for offer in offers:
            expected = f"- [ ] {offer['url']} | {offer['company']} | {offer['title']}"
            assert expected in content

    def test_append_format_is_correct(self, career_ops_dir):
        """Format matches exactly."""
        offers = [
            {"url": "http://example.com", "company": "Acme", "title": "Dev", "description": ""}
        ]

        bridge_mod.append_to_pipeline(career_ops_dir, offers)

        pipeline = career_ops_dir / "data" / "pipeline.md"
        content = pipeline.read_text()
        assert "- [ ] http://example.com | Acme | Dev" in content

    def test_append_includes_description_as_collapsible(self, career_ops_dir):
        """Job description is included as a <details> section."""
        offers = [
            {
                "url": "http://example.com",
                "company": "Acme",
                "title": "Dev",
                "description": "Build backend services using Python and Django.",
            }
        ]

        bridge_mod.append_to_pipeline(career_ops_dir, offers)

        pipeline = career_ops_dir / "data" / "pipeline.md"
        content = pipeline.read_text()
        assert "<details><summary>Description</summary>" in content
        assert "Build backend services using Python and Django." in content
        assert "</details>" in content

    def test_append_escapes_html_in_description(self, career_ops_dir):
        """HTML special characters in description are escaped."""
        offers = [
            {
                "url": "http://example.com",
                "company": "Acme",
                "title": "Dev",
                "description": "Work with <script> and & symbols",
            }
        ]

        bridge_mod.append_to_pipeline(career_ops_dir, offers)

        pipeline = career_ops_dir / "data" / "pipeline.md"
        content = pipeline.read_text()
        # Should be escaped
        assert "&lt;script&gt;" in content
        assert "&amp;" in content
        # Raw versions should not appear
        assert "<script>" not in content


class TestAppendToScanHistory:
    """Test bridge.append_to_scan_history function."""

    def test_append_scan_history_creates_file_with_header(self, career_ops_dir):
        """Creates file with correct header."""
        offers = [
            {"url": "https://job1.com", "company": "acme", "title": "engineer"}
        ]

        bridge_mod.append_to_scan_history(career_ops_dir, offers, "2026-05-12")

        hist = career_ops_dir / "data" / "scan-history.tsv"
        assert hist.exists()

        lines = hist.read_text().strip().split("\n")
        assert len(lines) >= 2  # Header + at least one row
        assert "url\tfirst_seen" in lines[0]

    def test_append_scan_history_appends_to_existing(self, career_ops_dir):
        """Appends to existing file."""
        hist = career_ops_dir / "data" / "scan-history.tsv"
        hist.parent.mkdir(parents=True, exist_ok=True)
        hist.write_text("url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n"
                        "https://old.com\t2026-05-01\tjobspy\tengineer\tacme\tadded\n")

        offers = [
            {"url": "https://new.com", "company": "globex", "title": "developer"}
        ]
        bridge_mod.append_to_scan_history(career_ops_dir, offers, "2026-05-12")

        content = hist.read_text()
        lines = content.strip().split("\n")
        assert len(lines) == 3  # Header + old + new
        assert "https://new.com" in content

    def test_append_scan_history_row_format(self, career_ops_dir):
        """Row format is correct."""
        offers = [
            {"url": "https://job1.com", "company": "acme", "title": "engineer"}
        ]
        today = "2026-05-12"

        bridge_mod.append_to_scan_history(career_ops_dir, offers, today)

        hist = career_ops_dir / "data" / "scan-history.tsv"
        lines = hist.read_text().strip().split("\n")
        # lines[1] is the data row (after header)
        assert "https://job1.com" in lines[1]
        assert "2026-05-12" in lines[1]
        assert "jobspy" in lines[1]
        assert "engineer" in lines[1]
        assert "acme" in lines[1]
        assert "added" in lines[1]

    def test_append_scan_history_creates_data_dir(self, tmp_path):
        """Creates data/ directory if missing."""
        career_ops = tmp_path / "career-ops"
        # Don't create data/ dir

        offers = [
            {"url": "https://job1.com", "company": "acme", "title": "engineer"}
        ]
        bridge_mod.append_to_scan_history(career_ops, offers, "2026-05-12")

        hist = career_ops / "data" / "scan-history.tsv"
        assert hist.exists()


class TestRun:
    """Test bridge.run function."""

    @pytest.mark.parametrize(
        "seed",
        [None, "", "title,company,job_url,relevance_score\n"],
        ids=["missing", "zero-byte", "header-only"],
    )
    def test_run_with_no_rows_returns_empty(
        self, career_ops_dir, monkeypatch, tmp_path, seed
    ):
        """All three "produced nothing" shapes are one condition to bridge.

        Header-only is the case that used to differ: it is the shape screen
        wrote on its all-seen path, and bridge's old `st_size == 0` test read it
        as a file with content — so bridge announced it was bridging and then
        found no rows. read_rows collapses the three, so they are parametrized
        rather than written out as three tests asserting one line.
        """
        filtered = tmp_path / "filtered_jobs.csv"
        if seed is not None:
            filtered.write_text(seed, encoding="utf-8")
        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)

        assert bridge_mod.run(career_ops_dir) == []

    def test_missing_career_ops_is_reported_even_with_no_rows(
        self, tmp_path, monkeypatch
    ):
        """A bad CAREER_OPS_PATH is the user's .env, not their scrape.

        read_rows treats one more shape as empty than the old size test did, so
        testing rows first would answer "run filter first" to someone whose
        actual fault is a path that doesn't exist.
        """
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text("title,company,job_url\n", encoding="utf-8")
        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)

        with pytest.raises(FileNotFoundError, match="career-ops not found"):
            bridge_mod.run(tmp_path / "nope")

    def test_run_missing_career_ops_raises(self, tmp_path, monkeypatch):
        """Missing career_ops_path raises FileNotFoundError."""
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text("title,company,job_url\nengineer,acme,https://job1.com\n")

        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)

        nonexistent = tmp_path / "nonexistent"
        with pytest.raises(FileNotFoundError):
            bridge_mod.run(nonexistent)

    def test_run_returns_count_of_new_offers(self, career_ops_dir, monkeypatch, tmp_path):
        """Returns list of added offers."""
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text(
            "title,company,job_url\n"
            "engineer,acme,https://job1.com\n"
            "developer,globex,https://job2.com\n"
            "dev,initech,https://job3.com\n"
        )

        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)

        result = bridge_mod.run(career_ops_dir)
        assert len(result) == 3

    def test_run_dedupes_by_url(self, career_ops_dir, monkeypatch, tmp_path):
        """Deduplicate by URL within a single run."""
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text(
            "title,company,job_url\n"
            "engineer,acme,https://job1.com\n"
            "developer,acme,https://job1.com\n"  # Same URL
            "dev,globex,https://job2.com\n"
        )

        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)

        result = bridge_mod.run(career_ops_dir)
        assert len(result) == 2

    def test_run_dedupes_by_company_role(self, career_ops_dir, monkeypatch, tmp_path):
        """Deduplicate by company::role (case-insensitive)."""
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text(
            "title,company,job_url\n"
            "engineer,ACME,https://job1.com\n"
            "engineer,acme,https://job2.com\n"  # Different URL, same company::title (case-insensitive)
            "developer,globex,https://job3.com\n"
        )

        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)

        result = bridge_mod.run(career_ops_dir)
        assert len(result) == 2

    def test_run_skips_urls_already_in_scan_history(self, career_ops_dir, monkeypatch, tmp_path):
        """Skip URLs already in scan-history.tsv."""
        hist = career_ops_dir / "data" / "scan-history.tsv"
        hist.parent.mkdir(parents=True, exist_ok=True)
        hist.write_text(
            "url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n"
            "https://job1.com\t2026-05-01\tjobspy\tengineer\tacme\tadded\n"
        )

        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text(
            "title,company,job_url\n"
            "engineer,acme,https://job1.com\n"  # Already seen
            "developer,globex,https://job2.com\n"
        )

        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)

        result = bridge_mod.run(career_ops_dir)
        assert len(result) == 1

    def test_run_skips_urls_from_pipeline_md(self, career_ops_dir, monkeypatch, tmp_path):
        """Skip URLs already in pipeline.md."""
        pipeline = career_ops_dir / "data" / "pipeline.md"
        pipeline.parent.mkdir(parents=True, exist_ok=True)
        pipeline.write_text(
            "# Pipeline\n"
            "## Pendientes\n"
            "- [ ] https://job1.com | acme | engineer\n"
        )

        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text(
            "title,company,job_url\n"
            "engineer,acme,https://job1.com\n"  # Already in pipeline
            "developer,globex,https://job2.com\n"
        )

        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)

        result = bridge_mod.run(career_ops_dir)
        assert len(result) == 1

    def test_run_skips_rows_with_missing_url(self, career_ops_dir, monkeypatch, tmp_path):
        """Skip rows with blank job_url."""
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text(
            "title,company,job_url\n"
            "engineer,acme,\n"  # Blank URL
            "developer,globex,https://job2.com\n"
        )

        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)

        result = bridge_mod.run(career_ops_dir)
        assert len(result) == 1

    def test_run_writes_to_both_pipeline_and_history(self, career_ops_dir, monkeypatch, tmp_path):
        """Both pipeline.md and scan-history.tsv are written."""
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text(
            "title,company,job_url,description,date_posted\n"
            "engineer,acme,https://job1.com,build apis,2026-05-12\n"
        )

        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)

        bridge_mod.run(career_ops_dir)

        pipeline = career_ops_dir / "data" / "pipeline.md"
        hist = career_ops_dir / "data" / "scan-history.tsv"

        assert pipeline.exists()
        assert hist.exists()
        assert "https://job1.com" in pipeline.read_text()
        assert "https://job1.com" in hist.read_text()

    def test_run_sorts_by_date_posted_newest_first(self, career_ops_dir, monkeypatch, tmp_path):
        """Offers are sorted by date_posted descending (newest first)."""
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text(
            "title,company,job_url,description,date_posted\n"
            "engineer,acme,https://job1.com,old job,2026-05-10\n"
            "developer,globex,https://job2.com,recent job,2026-05-12\n"
            "analyst,initech,https://job3.com,mid job,2026-05-11\n"
        )

        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)

        bridge_mod.run(career_ops_dir)

        pipeline = career_ops_dir / "data" / "pipeline.md"
        content = pipeline.read_text()

        # Find positions of each URL in the content
        job1_idx = content.find("https://job1.com")
        job2_idx = content.find("https://job2.com")
        job3_idx = content.find("https://job3.com")

        # Newest (job2) should come first, oldest (job1) last
        assert job2_idx < job3_idx < job1_idx


class TestEasyApplyUrls:
    """bridge persists the URLs that came from an easy_apply pass to a deduped,
    append-only side channel (career-ops/data/easy-apply-urls.txt) so the UI can
    gate the Indeed SmartApply apply button — JobSpy returns no per-job flag."""

    def test_append_and_load_roundtrip(self, career_ops_dir):
        bridge_mod.append_easy_apply_urls(career_ops_dir, ["https://a", "https://b"])
        assert bridge_mod.load_easy_apply_urls(career_ops_dir) == {"https://a", "https://b"}

    def test_append_dedupes_within_and_across_calls(self, career_ops_dir):
        bridge_mod.append_easy_apply_urls(career_ops_dir, ["https://a", "https://a"])
        bridge_mod.append_easy_apply_urls(career_ops_dir, ["https://a", "https://c"])
        assert bridge_mod.load_easy_apply_urls(career_ops_dir) == {"https://a", "https://c"}
        text = (career_ops_dir / "data" / "easy-apply-urls.txt").read_text(encoding="utf-8")
        assert text.count("https://a\n") == 1

    def test_append_ignores_blank(self, career_ops_dir):
        bridge_mod.append_easy_apply_urls(career_ops_dir, ["", "   ", "https://a"])
        assert bridge_mod.load_easy_apply_urls(career_ops_dir) == {"https://a"}

    def test_load_missing_file_returns_empty(self, career_ops_dir):
        assert bridge_mod.load_easy_apply_urls(career_ops_dir) == set()

    def test_run_records_only_easy_apply_urls(self, career_ops_dir, monkeypatch, tmp_path):
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text(
            "title,company,job_url,easy_apply\n"
            "engineer,acme,https://job1.com,True\n"
            "developer,globex,https://job2.com,False\n"
            "dev,initech,https://job3.com,True\n"
        )
        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)
        bridge_mod.run(career_ops_dir)
        assert bridge_mod.load_easy_apply_urls(career_ops_dir) == {
            "https://job1.com",
            "https://job3.com",
        }

    def test_run_records_easy_apply_url_even_when_already_seen(self, career_ops_dir, monkeypatch, tmp_path):
        # A URL already in scan-history is skipped for the tracker (a dup) but
        # must still be recorded in the easy-apply set, so the write happens
        # before the "no new offers" early return.
        hist = career_ops_dir / "data" / "scan-history.tsv"
        hist.write_text(
            "url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n"
            "https://job1.com\t2026-01-01\tjobspy\teng\tacme\tadded\n",
            encoding="utf-8",
        )
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text(
            "title,company,job_url,easy_apply\n"
            "engineer,acme,https://job1.com,True\n"
        )
        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)
        result = bridge_mod.run(career_ops_dir)
        assert result == []
        assert "https://job1.com" in bridge_mod.load_easy_apply_urls(career_ops_dir)


class TestPipelineMdHeadings:
    """career-ops writes the pending/processed headings in English now and reads
    both spellings (scan.mjs PENDING_MARKERS, reconcile-pipeline.mjs PENDING_RE).
    Matching only our Spanish one against a pipeline.md that scan.mjs created
    finds nothing and appends a SECOND pending section, splitting the queue."""

    OFFERS = [{"url": "https://x/j/9", "company": "Acme", "title": "SWE", "description": ""}]

    def _headings(self, career_ops_dir, initial):
        pipe = career_ops_dir / "data" / "pipeline.md"
        pipe.parent.mkdir(parents=True, exist_ok=True)
        if initial is not None:
            pipe.write_text(initial, encoding="utf-8")
        bridge_mod.append_to_pipeline(career_ops_dir, self.OFFERS)
        text = pipe.read_text(encoding="utf-8")
        return [l for l in text.splitlines() if l.startswith("## ")], text

    def test_appends_into_an_english_pending_section(self, career_ops_dir):
        heads, text = self._headings(
            career_ops_dir,
            "# Pipeline — Pending URLs\n\n## Pending\n\n"
            "- [ ] https://x/j/1 | Old | Role\n\n## Processed\n")
        assert heads == ["## Pending", "## Processed"], "must not add a 2nd pending section"
        assert "j/9" in text

    def test_appends_into_our_own_spanish_section(self, career_ops_dir):
        heads, text = self._headings(
            career_ops_dir, "# Pipeline\n\n## Pendientes\n\n- [ ] https://x/j/1 | Old | Role\n")
        assert heads == ["## Pendientes"]
        assert "j/9" in text

    def test_creates_a_section_when_the_file_has_none(self, career_ops_dir):
        heads, text = self._headings(career_ops_dir, "# Pipeline\n")
        assert heads == ["## Pendientes"]
        assert "j/9" in text

    def test_creates_the_file_from_scratch(self, career_ops_dir):
        heads, text = self._headings(career_ops_dir, None)
        assert heads == ["## Pendientes"]
        assert "j/9" in text


class TestDedupAcrossTrackerLayouts:
    """company::role dedup must key on the role, whichever tracker layout the
    file uses — a Via column shifts Role right by one."""

    ROW = "| 1 | 2026-08-25 | Acme | {} 4/5 | Applied | null | [1](reports/1.md) | n |\n"

    def test_via_layout_keys_on_the_role(self):
        md = ("| # | Date | Company | Via | Role | Score | Status | PDF | Report | Notes |\n"
              "|---|---|---|---|---|---|---|---|---|---|\n"
              + self.ROW.format("Robert Half | SWE |"))
        assert bridge_mod._parse_applications_md(md)[1] == {"acme::swe"}

    def test_canonical_layout_unchanged(self):
        md = ("| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
              "|---|---|---|---|---|---|---|---|---|\n"
              + self.ROW.format("SWE |"))
        assert bridge_mod._parse_applications_md(md)[1] == {"acme::swe"}

    def test_headerless_table_falls_back_to_positions(self):
        assert bridge_mod._parse_applications_md(
            self.ROW.format("SWE |"))[1] == {"acme::swe"}


class TestSectionHeadingVariants:
    """Real pipeline.md headings carry counts and qualifiers. Matching the
    heading as a whole line finds nothing and appends a SECOND pending section —
    the split queue this lookup exists to avoid, and a regression on our own
    Spanish spelling as well as career-ops' English one."""

    OFFERS = [{"url": "https://x/j/9", "company": "Acme", "title": "SWE", "description": ""}]

    @pytest.mark.parametrize("heading", [
        "## Pendientes", "## Pending",
        "## Pendientes (3)", "## Pending URLs",
    ])
    def test_appends_into_the_existing_section(self, career_ops_dir, heading):
        pipe = career_ops_dir / "data" / "pipeline.md"
        pipe.parent.mkdir(parents=True, exist_ok=True)
        pipe.write_text(f"# Pipeline\n\n{heading}\n\n- [ ] https://x/j/1 | Old | Role\n",
                        encoding="utf-8")
        bridge_mod.append_to_pipeline(career_ops_dir, self.OFFERS)
        text = pipe.read_text(encoding="utf-8")
        assert [l for l in text.splitlines() if l.startswith("## ")] == [heading]
        assert "j/9" in text


class TestRecheckDiscardsAreProvisional:
    """Stage-2 dedup drops a new URL whose company::role is already in the
    tracker, whatever the status — right for a decision (Applied, Rejected,
    SKIP, a person's Discard), wrong for the liveness re-check's Discard, which
    means the POSTING died. A same-titled re-post of that opening never reached
    evaluation (#163). The re-check marks its Discards in Notes; those rows
    don't dedup."""

    HEADER = ("| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
              "|---|---|---|---|---|---|---|---|---|\n")

    @staticmethod
    def _closed(date="2026-09-06"):
        from pipeline._batch_common import liveness_closed_mark
        return liveness_closed_mark(date, "HTTP 404")

    def _md(self, status, notes):
        return self.HEADER + f"| 1 | 2026-08-25 | Acme | Nurse | 4/5 | {status} | null | [1](reports/1.md) | {notes} |\n"

    def test_a_recheck_discard_does_not_dedup_a_re_post(self):
        md = self._md("Discarded", "https://a/old — APPLY — " + self._closed())
        assert bridge_mod._parse_applications_md(md)[1] == set()

    def test_a_persons_discard_still_does(self):
        assert bridge_mod._parse_applications_md(self._md("Discarded", "https://a/old — not for me"))[1] == {"acme::nurse"}

    def test_a_discard_after_a_reopen_is_a_persons(self):
        from pipeline._batch_common import reopened_mark
        md = self._md("Discarded", f"x — {self._closed()} — {reopened_mark('2026-09-08')}")
        assert bridge_mod._parse_applications_md(md)[1] == {"acme::nurse"}

    def test_the_mark_on_another_status_is_ignored(self):
        assert bridge_mod._parse_applications_md(self._md("SKIP", "x — " + self._closed()))[1] == {"acme::nurse"}

    def test_alias_spelling_of_discarded_counts(self):
        assert bridge_mod._parse_applications_md(self._md("Descartada", "x — " + self._closed()))[1] == set()

    def test_run_bridges_the_re_post(self, career_ops_dir, monkeypatch, tmp_path):
        """End to end: a new URL for a role the re-check Discarded is queued."""
        (career_ops_dir / "data" / "applications.md").write_text(
            "# Applications Tracker\n\n" + self._md("Discarded", "https://a/old — APPLY — " + self._closed()),
            encoding="utf-8")
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text("title,company,job_url,relevance_score,description,date_posted\n"
                            "Nurse,Acme,https://a/new,7,desc,2026-09-08\n", encoding="utf-8")
        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)
        assert [o["url"] for o in bridge_mod.run(career_ops_dir)] == ["https://a/new"]

    @pytest.mark.parametrize("status, pushed, seen", [
        ("Applied", False, True), ("Applied", True, True), ("Discarded", False, True),
        ("Evaluated", False, False), (None, False, False),
    ], ids=["applied", "applied-pushed", "discarded-by-hand", "guard-evaluated", "guard-nothing"])
    def test_a_status_set_on_the_board_is_a_decision(self, career_ops_dir, monkeypatch, status,
                                                     pushed, seen):
        """Applied set on such a card waits outside the file until a pull brings
        it back, so the re-post was evaluated, and paid for, again (#316). The
        guard cases are as on main."""
        from pipeline import state_sync
        from pipeline.app import data
        apps = career_ops_dir / "data" / "applications.md"
        apps.write_text(self._md("Discarded", "https://a/old — APPLY — " + self._closed()),
                        encoding="utf-8")
        monkeypatch.setenv("CAREER_OPS_PATH", str(career_ops_dir))
        if status:
            rows = data.parse_applications(apps)
            data.record_row_status(rows, rows[0], status, note=data.by_hand_note_for(
                rows[0]["notes"], status, today="2026-09-07"))
        if pushed:
            sent = data.load_status_overrides()
            data.save_status_overrides({})
            data.save_status_overrides({k: data.pushed_overlay_value(v) for k, v in sent.items()},
                                       state_sync.PUSHED_OVERRIDES_FILE)
        assert (("acme::nurse" in bridge_mod.load_seen(career_ops_dir)[1]) is seen)
        monkeypatch.setenv("CAREER_OPS_PATH", str(career_ops_dir.parent / "another"))
        assert "acme::nurse" not in bridge_mod.load_seen(career_ops_dir)[1]


class TestSameTitleOpenings:
    """One employer, one title: another opening when each posting states a
    requisition id of its own, the same job otherwise. What is left out as a
    repeat is named and remembered, so screen does not fetch it every day."""

    TITLE, COMPANY = "Patient Access Representative", "Birch Health"
    TRACKER = ("| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
               "|---|---|---|---|---|---|---|---|---|\n"
               "| 1 | 2026-08-25 | Birch Health | Patient Access Representative | 4/5 | Evaluated | null "
               "| [1](reports/1.md) | {} |\n")

    @staticmethod
    def _li(n):
        return f"https://www.linkedin.com/jobs/view/41000000{n}/"

    def _run(self, career_ops, monkeypatch, tmp_path, postings, notes=None):
        """bridge.run over [(url, place, description)], each posting's title and
        company the same, with one tracker row for them when `notes` is given."""
        if notes is not None:
            (career_ops / "data").mkdir(parents=True, exist_ok=True)
            (career_ops / "data" / "applications.md").write_text(
                self.TRACKER.format(notes), encoding="utf-8")
        filtered = tmp_path / "filtered_jobs.csv"
        with open(filtered, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["job_url", "title", "company", "location", "description"])
            for url, place, description in postings:
                w.writerow([url, self.TITLE, self.COMPANY, place, description])
        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)
        return [o["url"] for o in bridge_mod.run(career_ops)]

    @pytest.mark.parametrize("openings", [2, 3])
    def test_openings_with_their_own_ids_are_all_kept(
            self, career_ops_dir, monkeypatch, tmp_path, capsys, openings):
        cities = [(self._li(n), city, f"**Job ID:** 700{n}\n\nRegister patients.")
                  for n, city in ((1, "Dallas, TX"), (2, "Plano, TX"), (3, "Irving, TX"))][:openings]
        # One stating no id is listed first, and must not fold them into itself.
        no_id = ("https://www.indeed.com/viewjob?jk=9f", "Texas", "Register patients.")
        kept = self._run(career_ops_dir, monkeypatch, tmp_path, [no_id, *cities])
        assert sorted(kept) == [url for url, _, _ in cities]
        out = capsys.readouterr().out
        assert "left out 1 posting(s)" in out and "Texas" in out

    @pytest.mark.parametrize("first, second", [
        ("**Job ID:** 7001", "Job ID: 7001"),           # one opening on both boards
        ("Register patients.", "Register patients."),
        ("**Job ID:** 7001", "Register patients."),
        ("Register patients.", "**Job ID:** 7001"),
        # Ids merge-tracker cannot read back: kept, it would fold the two.
        ("**Job ID:** 2026_1234", "**Job ID:** 2026_1235"),
    ])
    def test_anything_else_is_one_job_and_said(
            self, career_ops_dir, monkeypatch, tmp_path, capsys, first, second):
        """The two links carry different board keys (a LinkedIn number, an Indeed
        `jk`), which name a posting and never an opening."""
        jk = "https://www.indeed.com/viewjob?jk=abc123"
        kept = self._run(career_ops_dir, monkeypatch, tmp_path,
                         [(self._li(1), "Dallas, TX", first), (jk, "Plano, TX", second)])
        assert kept == [self._li(1)]
        assert (f"[bridge]   Birch Health · Patient Access Representative · Plano, TX · {jk}\n"
                in capsys.readouterr().out)

    @pytest.mark.parametrize("notes, stated, kept", [
        ("req 7001 — https://x/1 — APPLY", "**Job ID:** 7002", True),
        ("req 7001 — https://x/1 — APPLY", "**Job ID:** 7001", False),
        # A re-evaluation's id counts beside the older one.
        ("req 7001 — https://x/1 — A; Re-eval 2026-09-01 (4→4.2): req 7002 — https://x/2 — B",
         "**Job ID:** 7002", False),
        # The mark reads back without the "R_", so the re-post must too.
        ("req R_1488728 — https://x/1 — APPLY", "Req ID: R\\_1488728", False),
        # An id in the model's own sentence is no employer's id.
        ("https://x/1 — APPLY, this is job 2 of 3", "**Job ID:** 7002", False),
        ("https://x/1 — APPLY", "**Job ID:** 7002", False),
    ])
    def test_against_the_tracker(self, career_ops_dir, monkeypatch, tmp_path, capsys,
                                 notes, stated, kept):
        urls = self._run(career_ops_dir, monkeypatch, tmp_path,
                         [(self._li(2), "Plano, TX", stated)], notes=notes)
        assert urls == ([self._li(2)] if kept else [])
        assert ("Plano, TX" in capsys.readouterr().out) is not kept      # said when left out

    def test_the_list_is_capped_and_leaves_out_links_already_seen(
            self, career_ops_dir, monkeypatch, tmp_path, capsys):
        seen = "https://x/seen"
        repeats = [(f"https://x/{n}", f"City {n}", "") for n in range(27)]
        self._run(career_ops_dir, monkeypatch, tmp_path,
                  [(seen, "Seen before", ""), *repeats], notes=f"{seen} — APPLY")
        lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("[bridge]")]
        assert lines[0].startswith("[bridge] left out 27 posting(s) as repeats")
        assert len(lines) == 1 + 25 + 1 + 1             # heading, the cap, the rest, "no new offers"
        assert lines[26] == "[bridge]   … and 2 more"
        assert not any("Seen before" in l for l in lines)

    CLOSED = "https://x/1 — APPLY — Closed 2026-12-20 (liveness re-check: HTTP 404)"

    def _seen(self, career_ops, day=None):
        return self._li(2) in bridge_mod.load_seen_urls(career_ops, today=day)

    def test_a_repeat_is_seen_while_the_role_it_repeats_is_on_the_board(
            self, career_ops_dir, monkeypatch, tmp_path):
        posting = [(self._li(2), "Plano, TX", "")]
        assert self._run(career_ops_dir, monkeypatch, tmp_path, posting,
                         notes="https://x/1 — APPLY") == []
        assert self._seen(career_ops_dir)
        # The posting it repeated closes: this one may be the one still open.
        tracker = career_ops_dir / "data" / "applications.md"
        tracker.write_text(self.TRACKER.format(self.CLOSED).replace("Evaluated", "Discarded"),
                           encoding="utf-8")
        assert not self._seen(career_ops_dir)
        assert self._run(career_ops_dir, monkeypatch, tmp_path, posting) == [self._li(2)]
        assert self._seen(career_ops_dir)               # queued now, so seen for good

    def test_a_repeat_is_looked_at_again_after_two_weeks(
            self, career_ops_dir, monkeypatch, tmp_path):
        self._run(career_ops_dir, monkeypatch, tmp_path, [(self._li(2), "Plano, TX", "")],
                  notes="https://x/1 — APPLY")
        today = date.today()
        assert self._seen(career_ops_dir, today + timedelta(days=13))
        assert not self._seen(career_ops_dir, today + timedelta(days=14))

    def test_a_repeat_of_a_role_not_on_the_board_yet_is_not_hidden(
            self, career_ops_dir, monkeypatch, tmp_path):
        """Its evaluation can still fail, which leaves this the only copy."""
        self._run(career_ops_dir, monkeypatch, tmp_path,
                  [(self._li(1), "Dallas, TX", ""), (self._li(2), "Plano, TX", "")])
        assert not self._seen(career_ops_dir)

    def test_a_tab_in_a_title_keeps_the_status_in_its_column(self, career_ops_dir):
        bridge_mod.append_to_scan_history(
            career_ops_dir, [{"url": "https://x", "title": "Night\tnurse\n", "company": "A\r\nB"}],
            "2026-05-12", status="repeat")
        hist = (career_ops_dir / "data" / "scan-history.tsv").read_text(encoding="utf-8")
        assert hist.splitlines()[1:] == ["https://x\t2026-05-12\tjobspy\tNight nurse \tA B\trepeat"]


class TestScanHistoryStatuses:
    """The status column's vocabulary is one constant, and the writer refuses
    anything outside it — a misspelling would otherwise mint a new status
    that load_seen then treats as permanent."""

    def test_the_four_statuses(self):
        assert bridge_mod.SCAN_HISTORY_STATUSES == (
            "added", "screened-dead", "screened-offsite", "repeat")

    @pytest.mark.parametrize("status", bridge_mod.SCAN_HISTORY_STATUSES)
    def test_every_known_status_is_written(self, career_ops_dir, status):
        bridge_mod.append_to_scan_history(
            career_ops_dir, [{"url": "https://x", "title": "t", "company": "c"}],
            "2026-05-12", status=status)
        hist = (career_ops_dir / "data" / "scan-history.tsv").read_text(encoding="utf-8")
        assert hist.splitlines()[1].endswith(f"\t{status}")

    def test_unknown_status_raises_before_writing(self, career_ops_dir):
        with pytest.raises(ValueError, match="screened-offside"):
            bridge_mod.append_to_scan_history(
                career_ops_dir, [{"url": "https://x", "title": "t", "company": "c"}],
                "2026-05-12", status="screened-offside")
        assert not (career_ops_dir / "data" / "scan-history.tsv").exists()


class TestScanHistoryExpiry:
    """An off-site drop is re-fetched once after sixty days rather than hidden
    forever when the user broadens their locations, and a repeat after two
    weeks; `added` and `screened-dead` stay permanent."""

    HEADER = "url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n"

    def _hist(self, career_ops_dir, *lines):
        hist = career_ops_dir / "data" / "scan-history.tsv"
        hist.parent.mkdir(parents=True, exist_ok=True)
        hist.write_text(self.HEADER + "".join(f"{l}\n" for l in lines), encoding="utf-8")

    def test_the_default_expiry(self):
        assert bridge_mod.SCAN_HISTORY_EXPIRY == {"screened-offsite": 60, "repeat": 14}

    def test_an_old_offsite_line_is_no_longer_seen(self, career_ops_dir):
        self._hist(career_ops_dir,
                   "https://old\t2026-01-01\tjobspy\tRep\tAcme\tscreened-offsite",
                   "https://fresh\t2026-08-01\tjobspy\tRep\tAcme\tscreened-offsite")
        seen = bridge_mod.load_seen_urls(career_ops_dir, today=date(2026, 9, 9))
        assert seen == {"https://fresh"}

    def test_exactly_sixty_days_expires(self, career_ops_dir):
        self._hist(career_ops_dir, "https://edge\t2026-07-11\tjobspy\tRep\tAcme\tscreened-offsite")
        assert bridge_mod.load_seen_urls(career_ops_dir, today=date(2026, 9, 9)) == set()
        assert bridge_mod.load_seen_urls(career_ops_dir, today=date(2026, 9, 8)) == {"https://edge"}

    @pytest.mark.parametrize("status", ["added", "screened-dead"])
    def test_the_permanent_statuses_never_expire(self, career_ops_dir, status):
        self._hist(career_ops_dir, f"https://old\t2020-01-01\tjobspy\tRep\tAcme\t{status}")
        assert bridge_mod.load_seen_urls(career_ops_dir, today=date(2026, 9, 9)) == {"https://old"}

    def test_a_linkedin_closure_from_before_the_fix_is_looked_at_again(self, career_ops_dir):
        """Screen read a closure out of the description until then, and a line
        does not say why it was written. Once recorded again it is permanent."""
        url = "https://www.linkedin.com/jobs/view/4419521927"
        dead = [f"{url}\t{day}\tjobspy\tRep\tAcme\tscreened-dead"
                for day in ("2026-12-20", bridge_mod.LINKEDIN_DEAD_TRUSTED_FROM.isoformat())]
        self._hist(career_ops_dir, dead[0], "https://elsewhere\t2026-12-20\tjobspy\tRep\tAcme\tscreened-dead")
        assert bridge_mod.load_seen_urls(career_ops_dir) == {"https://elsewhere"}
        self._hist(career_ops_dir, *dead)
        assert bridge_mod.load_seen_urls(career_ops_dir) == {url}
        self._hist(career_ops_dir, dead[0].replace("screened-dead", "added"))
        assert bridge_mod.load_seen_urls(career_ops_dir) == {url}

    def test_an_unparseable_date_is_permanent(self, career_ops_dir):
        self._hist(career_ops_dir, "https://odd\tyesterday\tjobspy\tRep\tAcme\tscreened-offsite")
        assert bridge_mod.load_seen_urls(career_ops_dir, today=date(2026, 9, 9)) == {"https://odd"}

    def test_a_short_line_is_permanent(self, career_ops_dir):
        self._hist(career_ops_dir, "https://short\t2020-01-01")
        assert bridge_mod.load_seen_urls(career_ops_dir, today=date(2026, 9, 9)) == {"https://short"}

    def test_empty_expiry_reads_everything(self, career_ops_dir):
        self._hist(career_ops_dir, "https://old\t2020-01-01\tjobspy\tRep\tAcme\tscreened-offsite")
        assert bridge_mod.load_seen_urls(career_ops_dir, {}, today=date(2026, 9, 9)) == {"https://old"}

    def test_a_custom_expiry_applies_to_the_status_named(self, career_ops_dir):
        self._hist(career_ops_dir, "https://old\t2026-09-01\tjobspy\tRep\tAcme\tscreened-dead")
        assert bridge_mod.load_seen_urls(
            career_ops_dir, {"screened-dead": 7}, today=date(2026, 9, 9)) == set()

    def test_load_seen_applies_the_same_rule(self, career_ops_dir):
        self._hist(career_ops_dir, "https://old\t2026-01-01\tjobspy\tRep\tAcme\tscreened-offsite")
        urls, _ = bridge_mod.load_seen(career_ops_dir, today=date(2026, 9, 9))
        assert urls == set()

    def test_run_re_bridges_an_expired_offsite_url(self, career_ops_dir, monkeypatch, tmp_path):
        # Once expired the URL is new to bridge again: it is queued, and its
        # fresh `added` line makes it permanent from then on.
        self._hist(career_ops_dir, "https://old\t2026-01-01\tjobspy\tRep\tAcme\tscreened-offsite")
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text("title,company,job_url,description\nRep,Acme,https://old,jd\n")
        monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered)
        monkeypatch.setattr(bridge_mod, "SCAN_HISTORY_EXPIRY", {"screened-offsite": 1})
        assert [o["url"] for o in bridge_mod.run(career_ops_dir)] == ["https://old"]
