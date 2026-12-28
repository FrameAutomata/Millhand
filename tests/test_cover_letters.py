"""Tests for pipeline/cover_letters.py (pure logic + run with a fake caller)."""

from pipeline import cover_letters
from pipeline import role_select as queue
from pipeline.candidate_profile import ApplyProfile


_TRACKER = """\
# Applications Tracker

| # | Date | Company | Role | Score | Status | PDF | Report | Notes |
|---|------|---------|------|-------|--------|-----|--------|-------|
| 1 | 2026-06-01 | Apexon | Engineer | 4.2/5 | Evaluated | ❌ | [001](reports/001.md) | https://www.linkedin.com/jobs/view/1 — fit |
| 2 | 2026-06-01 | Lowball Inc | Dev | 2.0/5 | Evaluated | ❌ | [002](reports/002.md) | https://example.com/2 — low |
"""


def _job(company="Apexon", role="Engineer", url="https://www.linkedin.com/jobs/view/1",
         report_path="reports/001.md", **kw):
    return queue.ApplyJob(num="1", company=company, role=role, url=url, score=4.5,
                          report_path=report_path, **kw)


class TestLetterPaths:
    def test_the_letter_lives_in_the_postings_kit(self, tmp_path):
        from pipeline import kit_files
        cover, marker = cover_letters.letter_paths(tmp_path, _job())
        assert cover.parent == kit_files.kit_dir(tmp_path, _job().url, _job().role)
        assert (cover.name, marker.name) == (kit_files.COVER_MD, kit_files.COVER_MARKER)

    def test_every_spelling_of_one_posting_is_one_letter(self, tmp_path):
        a = cover_letters.letter_paths(tmp_path, _job(url="https://www.linkedin.com/jobs/view/1/"))
        b = cover_letters.letter_paths(
            tmp_path, _job(url="https://www.linkedin.com/jobs/view/1?trackingId=x&refId=y"))
        assert a == b

    def test_no_posting_is_no_letter(self, tmp_path):
        import pytest
        with pytest.raises(ValueError):
            cover_letters.letter_paths(tmp_path, _job(url=""))
        assert cover_letters.letter_status(tmp_path, _job(url="")) == ("", "")


def _write_letter(co, job, text="MY LETTER", marker=None):
    from pipeline import kit_files
    cover, mark = cover_letters.letter_paths(co, job)
    cover.parent.mkdir(parents=True, exist_ok=True)
    cover.write_text(text, encoding="utf-8")
    kit_files.write_marker(mark, cover_letters._letter_mark(co, job) if marker is None else marker)


class TestLetterStatus:
    """A letter is the posting's, and current only for the role and the
    evaluation it was written for."""

    def test_a_letter_for_this_role_and_evaluation_is_ready(self, tmp_path):
        _write_letter(tmp_path, _job())
        assert cover_letters.letter_status(tmp_path, _job()) == ("ready", "MY LETTER")
        assert cover_letters.current_letter(tmp_path, _job()) == "MY LETTER"

    def test_a_re_evaluation_makes_it_stale(self, tmp_path):
        _write_letter(tmp_path, _job())
        later = _job(report_path="reports/007-apexon-2026-12-01.md")
        assert cover_letters.letter_status(tmp_path, later) == ("stale", "MY LETTER")
        assert cover_letters.current_letter(tmp_path, later) == ""

    def test_a_changed_cv_makes_it_stale_and_a_rewritten_one_does_not(self, tmp_path):
        cv = tmp_path / "cv.md"
        cv.write_text("49 merged PRs", encoding="utf-8")
        _write_letter(tmp_path, _job())
        cv.write_text("49 merged PRs", encoding="utf-8")        # setup saved again, same words
        assert cover_letters.letter_status(tmp_path, _job()) == ("ready", "MY LETTER")
        cv.write_text("53 merged PRs", encoding="utf-8")
        assert cover_letters.letter_status(tmp_path, _job()) == ("stale", "MY LETTER")
        assert cover_letters.current_letter(tmp_path, _job()) == ""

    def test_one_from_before_the_cv_was_recorded_is_stale(self, tmp_path):
        """Which CV it was written from is not known, so it is written again."""
        _write_letter(tmp_path, _job(), marker=cover_letters._written_for(_job()))
        assert cover_letters.letter_status(tmp_path, _job()) == ("stale", "MY LETTER")

    def test_another_roles_letter_in_the_kit_is_not_this_ones(self, tmp_path):
        """A job board's posting under two titles is one kit; the marker says
        whose letter it holds."""
        url = "https://www.linkedin.com/jobs/view/1"
        _write_letter(tmp_path, _job(role="Backend Engineer", url=url))
        assert cover_letters.letter_status(tmp_path, _job(role="Data Engineer", url=url)) == ("", "")

    def test_two_openings_on_one_careers_page_are_two_letters(self, tmp_path):
        url = "https://careers.acme.example/jobs"          # a page two openings share
        a, b = _job(role="Backend Engineer", url=url), _job(role="Data Engineer", url=url)
        assert cover_letters.letter_paths(tmp_path, a) != cover_letters.letter_paths(tmp_path, b)
        _write_letter(tmp_path, a, text="BACKEND LETTER")
        _write_letter(tmp_path, b, text="DATA LETTER")
        assert cover_letters.letter_status(tmp_path, a) == ("ready", "BACKEND LETTER")
        assert cover_letters.letter_status(tmp_path, b) == ("ready", "DATA LETTER")

    def test_a_letter_without_its_marker_is_not_current(self, tmp_path):
        _write_letter(tmp_path, _job())
        cover_letters.letter_paths(tmp_path, _job())[1].unlink()
        assert cover_letters.letter_status(tmp_path, _job()) == ("", "")

    def test_a_legacy_company_letter_is_never_read(self, tmp_path):
        (tmp_path / "output").mkdir()
        (tmp_path / "output" / "Apexon - cover.md").write_text("OLD", encoding="utf-8")
        assert cover_letters.letter_status(tmp_path, _job()) == ("", "")

    def test_meta_is_never_handed_metabases_letter(self, tmp_path):
        """The old lookup matched a company by substring, so "Meta" found any
        letter whose name contained it — Metabase's."""
        _write_letter(tmp_path, _job(company="Metabase", url="https://www.linkedin.com/jobs/view/2"))
        (tmp_path / "output" / "Metabase - cover.md").parent.mkdir(exist_ok=True)
        (tmp_path / "output" / "Metabase - cover.md").write_text("METABASE", encoding="utf-8")
        assert cover_letters.current_letter(tmp_path, _job(company="Meta")) == ""


class TestBuildPrompt:
    def test_includes_context_and_guardrails(self):
        p = ApplyProfile(full_name="Jordan Avery", email="t@x.com", city="Dallas", country="US")
        job = queue.ApplyJob(num="1", company="Apexon", role="Engineer", url="u", score=4.5,
                             report_path="reports/001.md")
        system, user = cover_letters.build_prompt(p, "MY CV TEXT", job, "REPORT NOTES")
        assert "Apexon" in user and "Engineer" in user
        assert "MY CV TEXT" in user and "REPORT NOTES" in user
        assert "Jordan Avery" in user
        assert "never invent" in system.lower()
        assert "take every number and date from the CV" in user


class TestGenerateForJob:
    def test_returns_the_current_letter_without_calling_llm(self, tmp_path, monkeypatch):
        _write_letter(tmp_path, _job(), "EXISTING")
        monkeypatch.setattr("pipeline.batch_evaluate._build_caller",
                            lambda p, m: (_ for _ in ()).throw(AssertionError("no LLM")))
        assert cover_letters.generate_for_job(tmp_path, _job(), provider="deepinfra") == "EXISTING"

    def test_generates_and_saves_when_missing(self, tmp_path):
        (tmp_path / "cv.md").write_text("CV", encoding="utf-8")
        text = cover_letters.generate_for_job(
            tmp_path, _job(), caller=lambda s, u: "Generated letter\nJordan")
        assert text == "Generated letter\nJordan"
        assert cover_letters.letter_status(tmp_path, _job()) == ("ready", text)

    def test_two_roles_at_one_company_keep_their_own_letters(self, tmp_path):
        """Each posting has its own file, so the second role is written a
        letter of its own — one call — and the first role's is left alone."""
        calls = []

        def caller(system, user):
            calls.append(user)
            return f"Letter {len(calls)}"
        first = _job(role="Backend Engineer", url="https://www.linkedin.com/jobs/view/1")
        second = _job(role="Data Engineer", url="https://www.linkedin.com/jobs/view/2")
        assert cover_letters.generate_for_job(tmp_path, first, caller=caller) == "Letter 1"
        assert cover_letters.generate_for_job(tmp_path, second, caller=caller) == "Letter 2"
        assert len(calls) == 2 and "Data Engineer" in calls[1]
        assert cover_letters.current_letter(tmp_path, first) == "Letter 1"
        assert cover_letters.current_letter(tmp_path, second) == "Letter 2"

    def test_a_failed_call_is_an_empty_letter_and_write_letter_says_why(self, tmp_path):
        import pytest

        def boom(system, user):
            raise ValueError("provider said no")
        assert cover_letters.generate_for_job(tmp_path, _job(), caller=boom) == ""
        with pytest.raises(cover_letters.LetterFailed) as info:
            cover_letters.write_letter(tmp_path, _job(), caller=boom, jd_text="")
        assert str(info.value) == "the AI call failed"
        assert "provider said no" in str(info.value.__cause__)      # for the log only
        assert not cover_letters.letter_paths(tmp_path, _job())[0].exists()

    def test_an_interrupted_write_never_leaves_another_roles_marker(self, tmp_path,
                                                                    monkeypatch):
        """A job board's posting under two titles is one kit. The letter used
        to be replaced before its marker, so a crash or a failed marker write
        left the Data Engineer's letter under the Backend Engineer's marker,
        offered to that role as its own current letter."""
        import pytest
        from pipeline import kit_files
        backend = _job(role="Backend Engineer")
        data = _job(role="Data Engineer")
        cover_letters.write_letter(tmp_path, backend, caller=lambda s, u: "BACKEND", jd_text="")
        assert cover_letters.letter_status(tmp_path, backend) == ("ready", "BACKEND")

        def full(path, text):
            raise OSError("No space left on device")
        monkeypatch.setattr(kit_files, "write_marker", full)
        with pytest.raises(OSError):
            cover_letters.write_letter(tmp_path, data, caller=lambda s, u: "DATA", jd_text="")
        assert cover_letters.letter_status(tmp_path, backend) == ("", "")
        assert cover_letters.letter_status(tmp_path, data) == ("", "")

    def test_an_empty_answer_is_no_letter(self, tmp_path):
        import pytest
        with pytest.raises(cover_letters.LetterFailed):
            cover_letters.write_letter(tmp_path, _job(), caller=lambda s, u: "  ", jd_text="")
        assert cover_letters.letter_status(tmp_path, _job()) == ("", "")

    def test_no_posting_is_refused_before_anything_is_spent(self, tmp_path):
        import pytest
        with pytest.raises(ValueError):
            cover_letters.write_letter(tmp_path, _job(url=""),
                                       caller=lambda s, u: pytest.fail("spent"), jd_text="")


class TestRun:
    def _career_ops(self, tmp_path):
        (tmp_path / "data").mkdir(parents=True)
        (tmp_path / "data" / "applications.md").write_text(_TRACKER, encoding="utf-8")
        (tmp_path / "cv.md").write_text("My CV — built APIs at Initech.", encoding="utf-8")
        (tmp_path / "reports").mkdir()
        (tmp_path / "reports" / "001.md").write_text("Strong API match.", encoding="utf-8")
        return tmp_path

    def _patch_caller(self, monkeypatch, fn):
        monkeypatch.setattr("pipeline.batch_evaluate._detect_provider", lambda: "deepinfra")
        monkeypatch.setattr("pipeline.batch_evaluate._build_caller",
                            lambda provider, model, **kw: fn)

    def test_writes_letter_for_high_fit_only(self, tmp_path, monkeypatch):
        co = self._career_ops(tmp_path)
        calls = []
        def caller(system, user):
            calls.append(user)
            return "Dear Apexon team,\n\nI build APIs.\n\nJordan Avery"
        self._patch_caller(monkeypatch, caller)

        n = cover_letters.run(co, min_score=4.0)
        assert n == 1                                  # only Apexon (4.2), not Lowball (2.0)
        [job] = queue.select(co, min_score=4.0)
        out = cover_letters.letter_paths(co, job)[0]
        assert out.exists() and "Dear Apexon" in out.read_text(encoding="utf-8")
        assert len(calls) == 1
        assert "Strong API match." in calls[0]         # report context fed in

    def test_skips_existing_unless_force(self, tmp_path, monkeypatch):
        co = self._career_ops(tmp_path)
        [job] = queue.select(co, min_score=4.0)
        _write_letter(co, job, "old letter")
        self._patch_caller(monkeypatch, lambda s, u: "new letter")
        out = cover_letters.letter_paths(co, job)[0]

        assert cover_letters.run(co, min_score=4.0) == 0          # skipped
        assert out.read_text(encoding="utf-8") == "old letter"
        assert cover_letters.run(co, min_score=4.0, force=True) == 1  # regenerated
        assert "new letter" in out.read_text(encoding="utf-8")

    def test_no_jobs_no_calls(self, tmp_path, monkeypatch):
        co = self._career_ops(tmp_path)
        self._patch_caller(monkeypatch, lambda s, u: (_ for _ in ()).throw(AssertionError("no call")))
        assert cover_letters.run(co, min_score=4.9) == 0          # nothing >= 4.9
