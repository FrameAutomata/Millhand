"""Tests for the LLM build/tailor step (Commit 3c-1).

resume_content turns PROFILE.md + a JD into a GROUNDED content-JSON for the 3b
renderer/fit. The LLM is injected as a fake caller so these run with no provider;
fit_to_page is patched so they need no LibreOffice.
"""
import itertools
import json
from pathlib import Path

import pytest

from pipeline import resume_content

# Taken before the class fixture below stands one in, for the test of the check itself.
REAL_RENDER_CHECK = resume_content.render_tools_missing

_PROFILE = """# Jane Doe — candidate profile

## Role fact bank
Acme Corp — Senior Engineer (2022–Present) — Cut p99 latency 40% and saved $2M/yr.

## Skills inventory
Python (Strong) · Go (Solid) · COBOL (Lighter / older — don't over-claim)
"""

_JD = "Senior Python Engineer. Must have Go and AWS. Backend systems at scale."

_CONTENT = {
    "name": "Jane Doe", "contact": "jane@example.com",
    "summary": "Senior engineer who ships backend systems at scale.",
    "skills": [{"label": "Languages", "items": "Python · Go"}],
    "experience": [{"org": "Acme Corp", "dates": "2022 – Present", "role": "Senior Engineer",
                    "loc": "Remote", "bullets": ["Cut p99 latency 40% and saved $2M/yr"]}],
    "projects_heading": "Projects", "projects": [],
    "education": ["B.S. Computer Science"],
}


class TestBuildPrompt:
    """The grounding contract: only PROFILE facts, keep metrics, honesty tiers,
    add/remove skills per JD, never invent, strict-JSON output."""

    def test_system_states_the_grounding_rules(self):
        system, _ = resume_content.build_prompt(_PROFILE, _JD)
        low = system.lower()
        assert "only" in low and ("profile" in low or "fact" in low)   # ground in PROFILE
        assert "invent" in low                                          # never invent
        assert "metric" in low                                          # keep metrics
        assert "json" in low                                            # strict JSON out

    def test_system_lists_the_schema_keys(self):
        system, _ = resume_content.build_prompt(_PROFILE, _JD)
        for key in ("name", "summary", "skills", "experience", "projects", "education"):
            assert key in system

    def test_user_carries_profile_jd_and_report(self):
        _, user = resume_content.build_prompt(_PROFILE, _JD, report="PROOF: shipped X to 5M")
        assert "Cut p99 latency 40%" in user        # PROFILE fact bank
        assert "Senior Python Engineer" in user     # the JD
        assert "PROOF: shipped X to 5M" in user     # eval-report proof-points

    def test_the_candidates_preferences_are_a_trusted_section_before_the_posting(self):
        """The candidate's own guidance is the one trusted instruction text in
        the user turn, so it is labelled apart from the untrusted posting and
        sits ahead of it."""
        system, user = resume_content.build_prompt(_PROFILE, _JD,
                                                   guidance="Lead with the latency work.")
        assert "TAILORING PREFERENCES (trusted" in user
        assert user.index("Lead with the latency work.") < user.index("=== TARGET JOB (untrusted")
        assert "TAILORING PREFERENCES" in system    # the rule that says how to treat them

    def test_how_much_a_page_holds_is_the_last_thing_said(self):
        """After a profile and a posting many times its length: said only among the
        rules, or not at all, every real draft came out too long."""
        _, user = resume_content.build_prompt(_PROFILE, _JD, report="PROOF", guidance="Lead with Go.")
        assert user.endswith(resume_content._ROOM) and "14 bullets IN TOTAL" in user
        assert resume_content._trim_feedback({"name": "Pat"}).endswith(resume_content._ROOM)
        # Two of eight real drafts made room by leaving out a whole job.
        assert "never by leaving out a job" in resume_content._ROOM

    def test_the_order_that_the_cutting_goes_by_is_asked_for(self):
        """resume_build.cut_order takes the last lines of a list, so they have to be the
        ones that matter least; and a model told never to drop a number can't choose."""
        system, _ = resume_content.build_prompt(_PROFILE, _JD)
        assert "put the line that matters most for this job first" in system
        assert "never drop" not in system.lower()

    def test_no_preferences_section_without_guidance(self):
        _, user = resume_content.build_prompt(_PROFILE, _JD, guidance="  ")
        assert "TAILORING PREFERENCES" not in user


class TestParseContentJson:
    def test_parses_bare_json(self):
        assert resume_content.parse_content_json(json.dumps(_CONTENT))["name"] == "Jane Doe"

    def test_strips_code_fences(self):
        raw = "```json\n" + json.dumps(_CONTENT) + "\n```"
        assert resume_content.parse_content_json(raw)["experience"][0]["org"] == "Acme Corp"

    def test_strips_surrounding_prose(self):
        raw = "Sure, here is the tailored résumé:\n\n" + json.dumps(_CONTENT) + "\n\nLet me know!"
        assert resume_content.parse_content_json(raw)["name"] == "Jane Doe"

    def test_rejects_non_json(self):
        with pytest.raises(ValueError):
            resume_content.parse_content_json("I'm sorry, I can't help with that.")

    def test_rejects_json_that_is_not_an_object(self):
        with pytest.raises(ValueError):
            resume_content.parse_content_json("[1, 2, 3]")


class TestBuildForJob:
    """build_for_job: caller → parse → fit_to_page. The caller is injected and
    fit_to_page is patched, so no provider and no LibreOffice are needed."""

    def _caller(self, raw):
        return lambda system, user: raw

    def test_builds_grounded_content_and_fits(self, tmp_path, monkeypatch):
        from pipeline import resume_build, resume_fit
        captured = {}
        built = resume_build.BuildResult(
            pdf=tmp_path / "r.pdf", scale=1.0,
            fit=resume_fit.FitResult(ok=True, code=0, verdict="OK", fill=0.95, pages=1, notes=[]))
        monkeypatch.setattr("pipeline.resume_build.fit_to_page",
                            lambda content, out_dir, **kw: captured.update(content=content) or built)
        out = resume_content.build_for_job(_PROFILE, _JD, tmp_path,
                                           caller=self._caller(json.dumps(_CONTENT)))
        assert out is built
        assert captured["content"]["experience"][0]["org"] == "Acme Corp"

    def test_returns_none_on_unparseable_output(self, tmp_path, monkeypatch):
        # Garbage LLM output must NOT reach the renderer — falls back to None so
        # the agent tailors the row itself (same contract as the old tailor).
        monkeypatch.setattr("pipeline.resume_build.fit_to_page",
                            lambda *a, **k: pytest.fail("garbage must not be rendered"))
        assert resume_content.build_for_job(_PROFILE, _JD, tmp_path,
                                            caller=self._caller("no JSON here, sorry")) is None

    def test_a_render_that_raises_is_none(self, tmp_path, monkeypatch):
        """The fit used to sit outside the failure handling, after the paid
        call: a missing LibreOffice raised out of the build."""
        def no_soffice(content, out_dir, **kw):
            raise RuntimeError("LibreOffice (soffice) is required to fit a résumé to one page")
        monkeypatch.setattr("pipeline.resume_build.fit_to_page", no_soffice)
        assert resume_content.build_for_job(_PROFILE, _JD, tmp_path,
                                            caller=self._caller(json.dumps(_CONTENT))) is None

    def test_returns_none_when_caller_fails(self, tmp_path):
        def boom(system, user):
            raise RuntimeError("provider down")
        # max_attempts=1 / base_delay=0 so the failure path doesn't sleep/retry.
        assert resume_content.build_for_job(_PROFILE, _JD, tmp_path, caller=boom,
                                            max_attempts=1, base_delay=0.0) is None


class TestCorrectiveTrim:
    """On overflow (content spills one page even at the smallest layout scale),
    build_for_job retries the LLM with 'trim' feedback instead of giving up — so a
    too-long tailoring is trimmed to fit rather than dropped for the default."""

    def _fit_by_name(self, name_to_pages):
        # fit_to_page stub keyed on content['name'] so a test can make the first
        # render overflow and the corrected one fit. Each fake fit writes a real
        # file into out_dir, as fit_to_page does, so the file accounting is real.
        from pipeline import resume_build, resume_fit
        n = itertools.count()

        def fake(content, out_dir, **kw):
            name = content.get("name")
            pages = name_to_pages.get(name, 1)
            pdf = Path(out_dir) / f".fit-{name}-{next(n)}.pdf"
            pdf.write_bytes(b"%PDF")
            fit = resume_fit.FitResult(ok=(pages == 1), code=(0 if pages == 1 else 3),
                                       verdict=("OK" if pages == 1 else "OVERFULL"),
                                       fill=0.95, pages=pages, notes=[])
            return resume_build.BuildResult(pdf=pdf, scale=0.9, fit=fit)
        return fake

    def _caller(self, names):
        seen = []

        def caller(system, user):
            seen.append(user)
            return json.dumps({"name": names[min(len(seen) - 1, len(names) - 1)], "experience": []})
        caller.seen = seen
        return caller

    def test_trim_round_recovers_from_overflow(self, tmp_path, monkeypatch):
        monkeypatch.setattr("pipeline.resume_build.fit_to_page",
                            self._fit_by_name({"Big": 2, "Trimmed": 1}))
        caller = self._caller(["Big", "Trimmed"])
        r = resume_content.build_for_job(_PROFILE, _JD, tmp_path, caller=caller, trim_rounds=1)
        assert r.fit.pages == 1 and len(caller.seen) == 2            # one corrective round fixed it
        # It is shown the draft that was too long: told only that there was one, a
        # model wrote another of the same length in a third of real builds.
        assert '"name": "Big"' in caller.seen[1] and "too long" in caller.seen[1]
        assert caller.seen[1].startswith(caller.seen[0])

    @staticmethod
    def _long(bullets):
        return json.dumps({"name": f"{bullets} lines", "experience": [
            {"org": org, "bullets": [f"{org} {n}" for n in range(bullets // 2 + (org == "Acme") * (bullets % 2))]}
            for org in ("Acme", "Globex")]})

    def _built(self, tmp_path, monkeypatch, *answers):
        """The build of these answers, on a page with room for ten bullets at the smallest
        scale: (what is on the page, how many were cut, the calls made)."""
        from tests.test_resume_build import page_holds
        page_holds(monkeypatch, 9.05)
        calls = []

        def caller(system, user):
            calls.append(user)
            if isinstance(answers[len(calls) - 1], Exception):
                raise answers[len(calls) - 1]
            return answers[len(calls) - 1]
        r = resume_content.build_for_job(_PROFILE, _JD, tmp_path, caller=caller, max_attempts=1)
        assert [p.name for p in tmp_path.iterdir()] == [r.pdf.name], "a render was left behind"
        assert r.fit.pages == 1
        return json.loads(r.pdf.read_text(encoding="utf-8"))[1]["name"], r.cut, len(calls)

    def test_a_few_lines_too_many_are_cut_and_no_draft_is_paid_for(self, tmp_path, monkeypatch, capsys):
        assert self._built(tmp_path, monkeypatch, self._long(13)) == ("13 lines", 3, 1)
        assert "3 bullet(s) left out" in capsys.readouterr().out

    def test_a_longer_one_is_sent_back_and_the_answer_cut_as_far_as_it_takes(self, tmp_path, monkeypatch):
        assert self._built(tmp_path, monkeypatch, self._long(14), self._long(8)) == ("8 lines", 0, 2)
        (made,) = tmp_path.iterdir()
        made.unlink()
        assert self._built(tmp_path, monkeypatch, self._long(20), self._long(18)) == ("18 lines", 8, 2)

    @pytest.mark.parametrize("answer", [
        RuntimeError("503"), "Sorry, I can't do that.", '{"experience": ["Acme"]}',
        json.dumps({"experience": [{"org": f"Acme {n}", "bullets": ["one"]} for n in range(20)]})],
        ids=["no answer", "no JSON", "can't be drawn", "still two pages"])
    def test_the_long_draft_is_used_when_the_second_is_no_use(self, tmp_path, monkeypatch, answer):
        """It was thrown away, and a résumé that was paid for twice was never made."""
        assert self._built(tmp_path, monkeypatch, self._long(16), answer) == ("16 lines", 6, 2)

    def test_no_trim_when_first_render_fits(self, tmp_path, monkeypatch):
        monkeypatch.setattr("pipeline.resume_build.fit_to_page",
                            self._fit_by_name({"Fits": 1}))
        caller = self._caller(["Fits"])
        r = resume_content.build_for_job(_PROFILE, _JD, tmp_path, caller=caller)
        assert r.fit.pages == 1 and len(caller.seen) == 1           # no wasted corrective call

    def test_returns_last_result_after_exhausting_trim_rounds(self, tmp_path, monkeypatch):
        # Still overflowing after the budget → return the last result; generate_for_job's
        # overflow guard then falls back to the default résumé.
        monkeypatch.setattr("pipeline.resume_build.fit_to_page",
                            self._fit_by_name({"Big": 2}))
        caller = self._caller(["Big"])
        r = resume_content.build_for_job(_PROFILE, _JD, tmp_path, caller=caller, trim_rounds=1)
        assert r.fit.pages == 2 and len(caller.seen) == 2           # 1 initial + 1 trim

    def test_overflowing_render_is_discarded_before_the_trim_round(self, tmp_path, monkeypatch):
        """The two-page render that triggered the trim is not the answer, so it
        must not be left in out_dir beside the one that fits (#164)."""
        monkeypatch.setattr("pipeline.resume_build.fit_to_page",
                            self._fit_by_name({"Big": 2, "Trimmed": 1}))
        r = resume_content.build_for_job(_PROFILE, _JD, tmp_path,
                                         caller=self._caller(["Big", "Trimmed"]), trim_rounds=1)
        assert r.fit.pages == 1 and r.pdf.exists()
        assert [p.name for p in tmp_path.iterdir()] == [r.pdf.name]   # the overflow is gone


def _one_page():
    from pipeline import resume_fit
    return resume_fit.FitResult(ok=True, code=0, verdict="OK", fill=0.95, pages=1, notes=[])


class TestGenerateForJob:
    """generate_for_job / build_resume: read PROFILE.md from the handoff dir →
    build → cache the PDF in the POSTING's kit. `_build` is patched so these
    need no LLM, and the render check says ready so they need no LibreOffice."""

    @pytest.fixture(autouse=True)
    def _renders(self, monkeypatch):
        monkeypatch.setattr(resume_content, "render_tools_missing", lambda: "")

    def _job(self, role="Engineer", url="https://www.linkedin.com/jobs/view/1"):
        from pipeline.role_select import ApplyJob
        return ApplyJob(num="1", company="Acme", role=role, url=url, score=4.5)

    def _dirs(self, tmp_path, profile=True):
        co = tmp_path / "career-ops"; (co / "output").mkdir(parents=True)
        pd = tmp_path / "handoff"; pd.mkdir()
        if profile:
            (pd / "PROFILE.md").write_text("# Jane\n## Role fact bank\nAcme — cut cost 40%.",
                                           encoding="utf-8")
        return co, pd

    @staticmethod
    def _built(pdf, fit=None):
        """A `_build` stand-in returning `pdf` (written now) as its result."""
        from pipeline import resume_build

        def build(profile_md, jd, out_dir, **kw):
            build.calls.append({"profile_md": profile_md, "jd": jd, "out_dir": out_dir, **kw})
            Path(pdf).write_bytes(b"%PDF-1.4 built")
            return resume_build.BuildResult(pdf=Path(pdf), scale=1.1, fit=fit), ""
        build.calls = []
        return build

    def test_missing_profile_returns_none(self, tmp_path, monkeypatch):
        co, pd = self._dirs(tmp_path, profile=False)
        monkeypatch.setattr(resume_content, "_build",
                            lambda *a, **k: pytest.fail("must not build without a PROFILE"))
        assert resume_content.generate_for_job(co, self._job(), profile_dir=pd) is None
        assert resume_content.build_resume(co, self._job(), profile_dir=pd) == (
            None, resume_content.NO_PROFILE)

    def test_a_blank_seed_is_no_profile(self, tmp_path, monkeypatch):
        """Built from the page of placeholders setup used to seed (#283), a
        résumé could only be placeholders; the agent tailors the row instead."""
        from pipeline import handoff
        co, pd = self._dirs(tmp_path, profile=False)
        (pd / "PROFILE.md").write_text(handoff.render_profile_md(), encoding="utf-8")
        monkeypatch.setattr(resume_content, "_build",
                            lambda *a, **k: pytest.fail("must not build from a blank seed"))
        assert resume_content.generate_for_job(co, self._job(), profile_dir=pd) is None

    def test_builds_and_caches_the_pdf_in_the_postings_kit(self, tmp_path, monkeypatch):
        from pipeline import kit_files
        co, pd = self._dirs(tmp_path)
        build = self._built(tmp_path / "winner.pdf")
        monkeypatch.setattr(resume_content, "_build", build)
        out = resume_content.generate_for_job(co, self._job(), profile_dir=pd,
                                              caller=lambda s, u: "")
        kit = kit_files.kit_dir(co, self._job().url, self._job().role)
        assert out == kit / kit_files.RESUME_PDF and out.exists()
        assert not (co / "output" / "Acme - resume.pdf").exists()       # never the company file
        assert "cut cost 40%" in build.calls[0]["profile_md"]            # PROFILE.md fed in
        assert kit_files.read_marker(kit / kit_files.RESUME_MARKER) == "Engineer"

    def test_two_roles_at_one_company_keep_their_own_resumes(self, tmp_path, monkeypatch):
        """One company file served every role there: building the second
        replaced the first, and asking for the first again paid again."""
        co, pd = self._dirs(tmp_path)
        first = self._job(role="Backend Engineer", url="https://www.linkedin.com/jobs/view/1")
        second = self._job(role="Data Engineer", url="https://www.linkedin.com/jobs/view/2")
        monkeypatch.setattr(resume_content, "_build", self._built(tmp_path / "a.pdf"))
        a = resume_content.generate_for_job(co, first, profile_dir=pd, caller=lambda s, u: "")
        monkeypatch.setattr(resume_content, "_build", self._built(tmp_path / "b.pdf"))
        b = resume_content.generate_for_job(co, second, profile_dir=pd, caller=lambda s, u: "")
        assert a != b and a.exists() and b.exists()
        monkeypatch.setattr(resume_content, "_build",
                            lambda *a, **k: pytest.fail("a current résumé is reused, not rebuilt"))
        assert resume_content.generate_for_job(co, first, profile_dir=pd) == a

    @pytest.mark.parametrize("missing", [resume_content.NO_SOFFICE, resume_content.NO_PDF_TOOLS])
    def test_nothing_is_spent_when_no_pdf_can_be_made(self, tmp_path, monkeypatch, missing):
        """Asked before the call: the fit raises without LibreOffice, and used
        to do so after the model had been paid."""
        co, pd = self._dirs(tmp_path)
        monkeypatch.setattr(resume_content, "render_tools_missing", lambda: missing)
        caller = lambda s, u: pytest.fail("the model was called with no way to render")  # noqa: E731
        assert resume_content.build_resume(co, self._job(), profile_dir=pd,
                                           caller=caller) == (None, missing)

    def test_the_render_check_asks_for_libreoffice_and_both_packages(self, monkeypatch):
        from pipeline import resume_tailor, soffice
        monkeypatch.setattr(resume_tailor, "find_soffice", lambda: None)
        assert REAL_RENDER_CHECK() == resume_content.NO_SOFFICE
        monkeypatch.setattr(resume_tailor, "find_soffice", lambda: "/usr/bin/soffice")
        monkeypatch.setattr(soffice, "pdf_tools_missing", lambda: ["pdfplumber"])
        assert REAL_RENDER_CHECK() == resume_content.NO_PDF_TOOLS
        monkeypatch.setattr(soffice, "pdf_tools_missing", lambda: [])
        assert REAL_RENDER_CHECK() == ""

    @pytest.mark.parametrize("raw, fit_raises, reason", [
        ("no JSON here", False, resume_content.NOT_JSON),
        (None, False, resume_content.CALL_FAILED),
        (json.dumps(_CONTENT), True, resume_content.RENDER_FAILED),
    ])
    def test_build_resume_says_why(self, tmp_path, monkeypatch, raw, fit_raises, reason):
        co, pd = self._dirs(tmp_path)

        def fit(content, out_dir, **kw):
            raise RuntimeError("soffice crashed")
        monkeypatch.setattr("pipeline.resume_build.fit_to_page",
                            fit if fit_raises else lambda *a, **k: pytest.fail("rendered"))

        def caller(system, user):
            if raw is None:
                raise ValueError("bad request")
            return raw
        monkeypatch.setattr("pipeline.batch_evaluate._call_with_retry",
                            lambda c, s, u, **k: c(s, u))
        assert resume_content.build_resume(co, self._job(), profile_dir=pd, caller=caller,
                                           jd_text="") == (None, reason)

    def test_overflowing_build_is_not_cached(self, tmp_path, monkeypatch):
        from pipeline import resume_fit
        co, pd = self._dirs(tmp_path)
        overflow = resume_fit.FitResult(ok=False, code=3, verdict="OVERFULL",
                                        fill=0.99, pages=2, notes=[])
        winner = tmp_path / "big.pdf"
        monkeypatch.setattr(resume_content, "_build", self._built(winner, fit=overflow))
        pdf_out, _ = resume_content.resume_paths(co, self._job())
        assert resume_content.build_resume(co, self._job(), profile_dir=pd) == (
            None, f"{resume_content.SPILLED} 2 pages")
        assert not pdf_out.exists()                           # a 2-page résumé is never cached
        assert not winner.exists()                            # …and the rejected render is removed (#164)

    def test_the_kit_holds_exactly_the_product_and_its_role_marker(self, tmp_path, monkeypatch):
        """After a build, the kit holds the product PDF and its .role marker
        and nothing else — the fit's scratch renders used to pile up beside
        the product (#164). The fake build writes its result INTO out_dir, as
        fit_to_page does, so the accounting is real."""
        from pipeline import resume_build
        co, pd = self._dirs(tmp_path)

        def fake_build(profile_md, jd, out_dir, **kw):
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            pdf = Path(out_dir) / ".fit-abc123-xyz.pdf"
            pdf.write_bytes(b"%PDF built")
            return resume_build.BuildResult(pdf=pdf, scale=1.1, fit=None), ""
        monkeypatch.setattr(resume_content, "_build", fake_build)
        out = Path(resume_content.generate_for_job(co, self._job(), profile_dir=pd,
                                                   caller=lambda s, u: ""))
        assert sorted(p.name for p in out.parent.iterdir()) == sorted([out.name, out.name + ".role"])

    def test_dead_report_link_still_feeds_the_report(self, tmp_path, monkeypatch):
        """The tracker's Report link is model-authored and can name a file the
        writer never created; the build then silently lost the report's proof
        points (#162). It now resolves by number, like the UI."""
        from pipeline.role_select import ApplyJob
        co, pd = self._dirs(tmp_path)
        (co / "reports").mkdir()
        (co / "reports" / "001-acme-2026-01-01.md").write_text("PROOF POINT: shipped X", encoding="utf-8")
        job = ApplyJob(num="1", company="Acme", role="Engineer", url="u", score=4.5,
                       report_path="reports/001-acme-&-co-–-engineer-2026-01-01.md")
        build = self._built(tmp_path / "w.pdf")
        monkeypatch.setattr(resume_content, "_build", build)
        resume_content.generate_for_job(co, job, profile_dir=pd, caller=lambda s, u: "")
        assert "PROOF POINT: shipped X" in build.calls[0]["report"]

    def test_the_candidates_tailoring_guidance_reaches_the_build_prompt(self, tmp_path, monkeypatch):
        """The wizard's tailoring guidance (career-ops/config/tailoring.md) must
        reach the tailor the work-order actually uses — this one never read it,
        so `--handoff-tailor` built every résumé without it."""
        from pipeline import resume_build
        co, pd = self._dirs(tmp_path)
        (co / "config").mkdir()
        (co / "config" / "tailoring.md").write_text("Lead with the cost savings.", encoding="utf-8")

        def fit(content, out_dir, **kw):
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            (Path(out_dir) / ".fit.pdf").write_bytes(b"%PDF")
            return resume_build.BuildResult(pdf=Path(out_dir) / ".fit.pdf", scale=1.0,
                                            fit=_one_page())
        monkeypatch.setattr("pipeline.resume_build.fit_to_page", fit)
        prompts = []

        def caller(system, user):
            prompts.append(user)
            return json.dumps(_CONTENT)

        resume_content.generate_for_job(co, self._job(), profile_dir=pd, caller=caller)
        assert prompts and "Lead with the cost savings." in prompts[0]
        assert "TAILORING PREFERENCES (trusted" in prompts[0]

    def test_a_change_of_preferences_rebuilds_a_cached_resume(self, tmp_path, monkeypatch):
        """Set, then cleared: both are a change. Clearing removes the file, so a
        comparison of mtimes would find nothing newer than the cache and keep
        handing out the résumé built for preferences the person deleted."""
        from pipeline import kit_files, resume_build
        co, pd = self._dirs(tmp_path)
        pdf_out, marker = resume_content.resume_paths(co, self._job())
        pdf_out.parent.mkdir(parents=True)
        pdf_out.write_bytes(b"%PDF cached")                   # newer than PROFILE.md,
        marker.write_text("Engineer", encoding="utf-8")       # built for this role
        winner = tmp_path / "w.pdf"
        built = []

        def build(*a, **k):
            built.append(k.get("guidance"))
            winner.write_bytes(b"%PDF fresh")
            return resume_build.BuildResult(pdf=winner, scale=1.0, fit=None), ""
        monkeypatch.setattr(resume_content, "_build", build)
        guidance = co / "config" / "tailoring.md"
        guidance.parent.mkdir()
        guidance.write_text("New preferences.", encoding="utf-8")
        resume_content.generate_for_job(co, self._job(), profile_dir=pd, caller=lambda s, u: "")
        resume_content.generate_for_job(co, self._job(), profile_dir=pd, caller=lambda s, u: "")
        assert built == ["New preferences."]                  # built once, then reused
        guidance.unlink()                                     # a blank Save removes the file
        resume_content.generate_for_job(co, self._job(), profile_dir=pd, caller=lambda s, u: "")
        assert built == ["New preferences.", ""]
        assert kit_files.read_marker(marker) == "Engineer"

    def test_a_marker_reads_back_as_written_with_or_without_a_role(self):
        """The marker is read back stripped, so what is written must be too —
        an empty role used to lead with a newline and never match again."""
        for role in ("", "Engineer"):
            for guidance in ("", "Lead with outcomes."):
                built_for = resume_content._built_for(role, guidance)
                assert built_for == built_for.strip()

    def test_reuses_cached_pdf_newer_than_profile_and_role(self, tmp_path, monkeypatch):
        co, pd = self._dirs(tmp_path)
        pdf_out, marker = resume_content.resume_paths(co, self._job())
        pdf_out.parent.mkdir(parents=True)
        pdf_out.write_bytes(b"%PDF cached")                   # cache newer than PROFILE.md…
        marker.write_text("Engineer", encoding="utf-8")       # …and tailored for this role
        monkeypatch.setattr(resume_content, "_build",
                            lambda *a, **k: pytest.fail("a matching fresh cache must be reused, not rebuilt"))
        assert Path(resume_content.generate_for_job(co, self._job(), profile_dir=pd)) == pdf_out

    def test_rebuilds_when_cached_role_differs(self, tmp_path, monkeypatch):
        """A job board's posting under two titles is one kit: a résumé built
        for the other title there is not this role's, and is rebuilt."""
        from pipeline import kit_files
        co, pd = self._dirs(tmp_path)
        pdf_out, marker = resume_content.resume_paths(co, self._job())
        pdf_out.parent.mkdir(parents=True)
        pdf_out.write_bytes(b"%PDF for a different role")
        marker.write_text("Backend Engineer", encoding="utf-8")
        build = self._built(tmp_path / "new.pdf")
        monkeypatch.setattr(resume_content, "_build", build)
        resume_content.generate_for_job(co, self._job(), profile_dir=pd, caller=lambda s, u: "")
        assert len(build.calls) == 1                          # rebuilt (role mismatch), not reused
        assert kit_files.read_marker(marker) == "Engineer"    # marker updated


    def test_an_interrupted_write_never_leaves_another_roles_marker(self, tmp_path,
                                                                    monkeypatch):
        """The PDF used to replace the cached one before its marker was
        written, so a crash or a failed marker write left the Data Engineer's
        résumé under the Backend Engineer's marker, offered as that role's."""
        from pipeline import kit_files
        co, pd = self._dirs(tmp_path)
        monkeypatch.setattr(resume_content, "render_tools_missing", lambda: "")
        monkeypatch.setattr(resume_content, "_build", self._built(tmp_path / "a.pdf"))
        backend, data = self._job(role="Backend Engineer"), self._job(role="Data Engineer")
        assert resume_content.build_resume(co, backend, profile_dir=pd, caller=lambda s, u: "",
                                           jd_text="")[0]
        assert resume_content.resume_status(co, backend, profile_dir=pd)[0] == "tailored"
        monkeypatch.setattr(resume_content, "_build", self._built(tmp_path / "b.pdf"))

        def full(path, text):
            raise OSError("No space left on device")
        monkeypatch.setattr(kit_files, "write_marker", full)
        with pytest.raises(OSError):
            resume_content.build_resume(co, data, profile_dir=pd, caller=lambda s, u: "",
                                        jd_text="")
        assert resume_content.resume_status(co, backend, profile_dir=pd) == ("", None)
        assert resume_content.resume_status(co, data, profile_dir=pd) == ("", None)


class TestResumeStatus:
    """What a kit's page is told about the posting's résumé — read and nothing
    else."""

    def _setup(self, tmp_path, marker="Engineer", profile_newer=False):
        import os
        co = tmp_path / "career-ops"
        pd = tmp_path / "handoff"
        pd.mkdir(parents=True)
        profile = pd / "PROFILE.md"
        profile.write_text("# Jane\n", encoding="utf-8")
        job = TestGenerateForJob._job(TestGenerateForJob())
        pdf, mark = resume_content.resume_paths(co, job)
        pdf.parent.mkdir(parents=True)
        pdf.write_bytes(b"%PDF")
        mark.write_text(marker, encoding="utf-8")
        older, newer = (pdf, profile) if profile_newer else (profile, pdf)
        os.utime(older, (1_000_000, 1_000_000))
        os.utime(newer, (2_000_000, 2_000_000))
        return co, pd, job, pdf

    def test_current_is_tailored(self, tmp_path):
        co, pd, job, pdf = self._setup(tmp_path)
        assert resume_content.resume_status(co, job, profile_dir=pd) == ("tailored", pdf)
        assert resume_content.cached_resume(co, job, profile_dir=pd) == pdf

    def test_an_older_profile_build_is_stale_but_still_this_roles(self, tmp_path):
        co, pd, job, pdf = self._setup(tmp_path, profile_newer=True)
        assert resume_content.resume_status(co, job, profile_dir=pd) == ("stale", pdf)
        assert resume_content.cached_resume(co, job, profile_dir=pd) is None

    def test_other_preferences_are_stale(self, tmp_path):
        co, pd, job, pdf = self._setup(tmp_path, marker="Engineer\nguidance 0123456789abcdef")
        assert resume_content.resume_status(co, job, profile_dir=pd) == ("stale", pdf)

    def test_another_roles_build_is_none(self, tmp_path):
        co, pd, job, _ = self._setup(tmp_path, marker="Backend Engineer")
        assert resume_content.resume_status(co, job, profile_dir=pd) == ("", None)

    def test_a_pdf_without_its_marker_is_none(self, tmp_path):
        """What an interrupted build leaves. With no role and no preferences
        the marker a build writes is empty, so it is the FILE that says a
        build finished — an absent one read as an empty one is "tailored"."""
        import dataclasses
        co, pd, job, _ = self._setup(tmp_path, marker="")
        job = dataclasses.replace(job, role="")        # a LinkedIn posting: the same kit
        pdf, mark = resume_content.resume_paths(co, job)
        assert resume_content.resume_status(co, job, profile_dir=pd)[0] == "tailored"   # control
        mark.unlink()
        assert resume_content.resume_status(co, job, profile_dir=pd) == ("", None)

    def test_reading_it_writes_nothing(self, tmp_path):
        co, pd, job, _ = self._setup(tmp_path)
        before = sorted((p, p.stat().st_mtime_ns) for p in tmp_path.rglob("*"))
        resume_content.resume_status(co, job, profile_dir=pd)
        resume_content.cached_resume(co, job, profile_dir=pd)
        assert sorted((p, p.stat().st_mtime_ns) for p in tmp_path.rglob("*")) == before
