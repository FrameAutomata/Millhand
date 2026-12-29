"""pipeline/apply_kit.py: what an apply kit is, read (`kit_state`) and built
(`build`). No provider, no LibreOffice and no network: the résumé build
(`resume_content._build`), both callers and the fetch are stood in, the
handoff folder is under tmp, and the render check says what each test needs."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import (apply_kit, cover_letters, employer_posting, handoff, kit_files, resume_build,
                      resume_content, resume_tailor)
from pipeline.app import data

LINKEDIN = "https://www.linkedin.com/jobs/view/4012345678"
CAREERS = "https://careers.acme.example/jobs/77"

PROFILE = """# Pat Doe — candidate profile

## Role fact bank
- **Acme:** cut churn 30% for 2,000 veterans' families

## Standing answers
What applications keep asking — answer once here, reuse everywhere:

- **Work authorization:** US citizen — no sponsorship required
- **Compensation target:** $90,000
  negotiable for remote
- **Gender:** Female
- **EEO self-ID:** decline
- **Self-identification (gender, race/ethnicity, veteran, disability):** decline or choose "prefer not to answer" wherever the form offers it.
- Available to start in two weeks

## Tailoring rules
- **Lead with:** outcomes
"""


def _tracker(*rows):
    head = ("| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|------|---------|------|-------|--------|-----|--------|-------|\n")
    return head + "".join(
        f"| {n} | 2026-12-01 | {company} | {role} | {score} | Evaluated | ❌ | "
        f"[{n:03d}](reports/{n:03d}-x.md) | {notes} |\n"
        for n, company, role, score, notes in rows)


@pytest.fixture
def kit(tmp_path, monkeypatch):
    """A copy with a CV, profile.yml (the name downloads are saved under), a
    PROFILE.md in a tmp handoff folder, a PDF résumé, and every paid or
    outside thing stood in. `h.row(...)` parses one tracker row as the UI
    does; `h.resume_calls` / `h.cover_calls` / `h.answer_calls` are the
    requests sent for each; `h.fetches` the pages fetched; `h.steps` and `h.spent` what build
    reported."""
    co = tmp_path / "career-ops"
    root = tmp_path / "checkout"
    (co / "config").mkdir(parents=True)
    (co / "reports").mkdir()
    for n in (1, 2):
        (co / "reports" / f"{n:03d}-x.md").write_text("# Report\nStrong fit.", encoding="utf-8")
    (co / "cv.md").write_text("# Pat Doe\nCut churn 30%.", encoding="utf-8")
    (co / "config" / "profile.yml").write_text('candidate:\n  full_name: "Pat Doe"\n',
                                               encoding="utf-8")
    (root / "resumes").mkdir(parents=True)
    (root / "resumes" / "resume.pdf").write_bytes(b"%PDF-1.4 base")
    out = tmp_path / "handoff"
    out.mkdir()
    (out / handoff.HANDOFF_PROFILE).write_text(PROFILE, encoding="utf-8")
    monkeypatch.setenv("HANDOFF_OUT_DIR", str(out))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(resume_content, "render_tools_missing", lambda: "")

    h = SimpleNamespace(co=co, root=root, out=out, resume_calls=[], cover_calls=[],
                        answer_calls=[], answers={"answers": []},
                        fetches=[], steps=[], spent=[], cover_answer="Dear Acme,\n\nPat Doe",
                        build_why="")

    def build(profile_md, jd, out_dir, *, caller=None, **kw):
        caller("system", f"PROFILE\n{profile_md}\nJD\n{jd}")
        if h.build_why:
            return None, h.build_why
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        pdf = Path(out_dir) / ".fit-test.pdf"
        pdf.write_bytes(b"%PDF-1.4 tailored")
        return resume_build.BuildResult(pdf=pdf, scale=1.0, fit=None), ""
    monkeypatch.setattr(resume_content, "_build", build)

    def caller_for(calls, answer):
        def make(provider, model, *, on_request=None):
            def call(system, user):
                on_request()
                if "=== CANDIDATE PROFILE ===" in user:      # the form's questions
                    h.answer_calls.append(user)
                    return json.dumps(h.answers)
                calls.append(user)
                value = answer()
                if isinstance(value, BaseException):
                    raise value
                return value
            return call
        return make
    monkeypatch.setattr(resume_tailor, "_resolve_caller",
                        caller_for(h.resume_calls, lambda: "{}"))
    monkeypatch.setattr(cover_letters, "_resolve_caller",
                        caller_for(h.cover_calls, lambda: h.cover_answer))

    def fetch(url, timeout=8, *, public_only=False):
        h.fetches.append((url, public_only))
        return "uncertain", "offline", ""
    monkeypatch.setattr("pipeline.screen.fetch_and_classify", fetch)

    def row(score="4.6/5", notes=f"{LINKEDIN} — strong fit", company="Acme", role="Engineer",
            n=1):
        [r] = data.parse_applications_text(_tracker((n, company, role, score, notes)))
        return r
    h.row = row

    def build_kit(r, **kw):
        kw.setdefault("on_step", h.steps.append)
        kw.setdefault("spend", lambda p, m, c: h.spent.append((p, m, c)))
        return apply_kit.build(co, root, r, **kw)
    h.build = build_kit
    h.state = lambda r, hosted=False: apply_kit.kit_state(co, root, r, hosted=hosted)
    return h


# ── standing answers ─────────────────────────────────────────────────────────

class TestStandingAnswers:
    def test_the_section_through_the_redactor_then_the_self_id_line(self, kit):
        answers = apply_kit.standing_answers(kit.out / handoff.HANDOFF_PROFILE)
        assert answers == [
            {"label": "Work authorization", "value": "US citizen — no sponsorship required"},
            {"label": "Compensation target", "value": "$90,000 negotiable for remote"},
            {"label": "", "value": "Available to start in two weeks"},
            {"label": apply_kit.SELF_ID_LABEL, "value": apply_kit.SELF_ID_LINE},
        ]
        said = json.dumps(answers)
        assert "Female" not in said and "EEO" not in said and "decline" not in said
        assert "veterans' families" not in said              # another section's bullet

    def test_it_reads_only_through_the_redacted_read(self, kit, monkeypatch):
        seen = []
        monkeypatch.setattr(apply_kit, "profile_master_for_prompt",
                            lambda path: seen.append(path) or "")
        apply_kit.standing_answers(kit.out / handoff.HANDOFF_PROFILE)
        assert seen == [kit.out / handoff.HANDOFF_PROFILE]

    @pytest.mark.parametrize("text", [None, "# Pat\n\n## Role fact bank\n- x\n",
                                      handoff.render_profile_md()])
    def test_no_section_or_no_profile_is_only_the_self_id_line(self, kit, text):
        path = kit.out / handoff.HANDOFF_PROFILE
        if text is None:
            path.unlink()
        else:
            path.write_text(text, encoding="utf-8")
        assert apply_kit.standing_answers(path) == [
            {"label": apply_kit.SELF_ID_LABEL, "value": apply_kit.SELF_ID_LINE}]

    def test_the_seeds_own_answers_are_read(self, kit):
        """render_profile_md's section, as setup writes it: its intro line is
        not an answer, and its self-ID instruction is dropped by the redactor
        and said by code instead."""
        path = kit.out / handoff.HANDOFF_PROFILE
        path.write_text(handoff.render_profile_md(
            cv_md="# Pat Doe\nCut churn 30%.",
            profile={"work_authorization": {"citizenship": "US citizen",
                                            "requires_sponsorship": False},
                     "compensation": {"target_range": "$90k"},
                     "location": {"city": "Dallas", "state": "TX"}}), encoding="utf-8")
        answers = apply_kit.standing_answers(path)
        labels = [a["label"] for a in answers]
        assert labels == ["Work authorization", "Compensation target", "Location",
                          apply_kit.SELF_ID_LABEL]
        assert handoff.STANDING_ANSWERS_INTRO not in json.dumps(answers)

    def test_the_seeds_fill_in_prompts_are_no_answers(self, kit):
        """Where profile.yml holds none, the seed writes a prompt — "(add a
        target range)" — which a Copy button would paste into a form."""
        path = kit.out / handoff.HANDOFF_PROFILE
        path.write_text(handoff.render_profile_md(
            cv_md="# Pat Doe\nCut churn 30%.",
            profile={"compensation": {"target_range": "$90k"}}), encoding="utf-8")
        answers = apply_kit.standing_answers(path)
        assert [a["label"] for a in answers] == ["Compensation target", apply_kit.SELF_ID_LABEL]
        assert not handoff.STANDING_ANSWER_PROMPTS & {a["value"] for a in answers}

    @pytest.mark.parametrize("seeded", ["missing", "blank seed"])
    def test_before_the_first_build_the_answers_are_profile_ymls(self, kit, seeded):
        """A copy set up by setup-profile.mjs or by hand has no PROFILE.md in
        the handoff folder until a build bootstraps it (or one from before
        #283's blank seed). The kit read the folder alone, so it said there
        were no answers while profile.yml held them; it reads what the build
        would seed, and writes nothing."""
        path = kit.out / handoff.HANDOFF_PROFILE
        if seeded == "missing":
            path.unlink()
        else:
            path.write_text(handoff.render_profile_md(), encoding="utf-8")
        (kit.co / "config" / "profile.yml").write_text(
            'candidate:\n  full_name: "Pat Doe"\nwork_authorization:\n  citizenship: US citizen\n'
            '  requires_sponsorship: false\ncompensation:\n  target_range: "$90,000"\n'
            'location:\n  city: Dallas\n  state: TX\n', encoding="utf-8")
        before = sorted((p, p.stat().st_mtime_ns) for p in kit.out.rglob("*"))
        state = kit.state(kit.row())
        assert state["answers"] == [
            {"label": "Work authorization", "value": "US citizen — no sponsorship required"},
            {"label": "Compensation target", "value": "$90,000"},
            {"label": "Location", "value": "Dallas, TX"}]
        assert state["answers_note"] == ""
        assert sorted((p, p.stat().st_mtime_ns) for p in kit.out.rglob("*")) == before
        # The build then seeds that same profile, and says the same answers.
        kit.build(kit.row(score="2.0/5"))
        assert path.is_file() and kit.state(kit.row())["answers"] == state["answers"]

    def test_an_edited_profile_is_read_as_it_is(self, kit):
        """A PROFILE.md the person or the agent has written is theirs: the kit
        reads it, never the seed profile.yml would make."""
        (kit.co / "config" / "profile.yml").write_text(
            'candidate:\n  full_name: "Pat Doe"\ncompensation:\n  target_range: "$1"\n',
            encoding="utf-8")
        values = [a["value"] for a in kit.state(kit.row())["answers"]]
        assert "$90,000 negotiable for remote" in values and "$1" not in values

    def test_kit_state_says_the_self_id_line_apart(self, kit):
        state = kit.state(kit.row())
        assert state["self_id_note"] == apply_kit.SELF_ID_LINE
        assert all(a["label"] != apply_kit.SELF_ID_LABEL for a in state["answers"])
        assert state["answers_note"] == ""
        (kit.out / handoff.HANDOFF_PROFILE).unlink()
        state = kit.state(kit.row())
        assert state["answers"] == [] and state["answers_note"] == apply_kit.NO_ANSWERS


# ── the tailoring line ───────────────────────────────────────────────────────

def test_the_line_is_apply_tailor_min_score_else_apply_min_score(monkeypatch):
    from pipeline._batch_common import APPLY_MIN_SCORE
    monkeypatch.delenv("APPLY_TAILOR_MIN_SCORE", raising=False)
    assert apply_kit.tailor_line() == APPLY_MIN_SCORE
    monkeypatch.setenv("APPLY_TAILOR_MIN_SCORE", "3.5")
    assert apply_kit.tailor_line() == 3.5


# ── reading a kit ────────────────────────────────────────────────────────────

class TestKitState:
    def test_before_any_build(self, kit):
        state = kit.state(kit.row())
        assert state["built"] is False and state["built_at"] == ""
        assert state["key"] == kit_files.kit_key(LINKEDIN, "Engineer")
        assert (state["company"], state["role"], state["posting_url"]) == (
            "Acme", "Engineer", LINKEDIN)
        assert state["resume"] == {"state": "untailored", "label": "Your résumé (not tailored)",
                                   "note": apply_kit.NOT_BUILT_RESUME, "url": None}
        assert state["cover"] == {"state": "none", "text": "",
                                  "note": apply_kit.NOT_BUILT_COVER, "url": None}
        assert state["tailor_anyway"] is False and state["line_note"] == ""
        assert state["below_line"] is False and state["line"] == apply_kit.tailor_line()

    def test_reading_writes_nothing_and_spends_nothing(self, kit):
        before = sorted((p, p.stat().st_mtime_ns) for p in kit.co.parent.rglob("*"))
        kit.state(kit.row())
        kit.state(kit.row(score="2.0/5"), hosted=True)
        assert sorted((p, p.stat().st_mtime_ns) for p in kit.co.parent.rglob("*")) == before
        assert kit.resume_calls == kit.cover_calls == kit.fetches == []

    def test_no_posting_is_no_kit(self, kit):
        with pytest.raises(ValueError):
            kit.state(kit.row(notes="no link here"))
        with pytest.raises(ValueError):
            kit.build(kit.row(notes="no link here"))

    def test_the_row_facts_ride_along(self, kit):
        r = kit.row()
        r["area"], r["easy_apply"] = "On-site Chicago, IL", True
        state = kit.state(r)
        assert state["area"] == "On-site Chicago, IL" and state["easy_apply"] is True
        assert state["status"] == "Evaluated" and state["score"] == 4.6
        assert state["report_num"] == "001"


# ── building one ─────────────────────────────────────────────────────────────

class TestBuild:
    def test_a_whole_build(self, kit):
        out = kit.build(kit.row())
        both = apply_kit.report_only_note(True, True)
        assert out == {"built": True, "resume": "tailored", "cover": "ready",
                       "notes": [both], "jd_source": apply_kit.JD_REPORT}
        assert kit.steps == [apply_kit.STEP_PROFILE, apply_kit.STEP_DESCRIPTION,
                             apply_kit.STEP_EMPLOYER, apply_kit.STEP_RESUME, apply_kit.STEP_COVER,
                             apply_kit.STEP_QUESTIONS, apply_kit.STEP_SAVE]
        assert len(kit.resume_calls) == len(kit.cover_calls) == len(kit.answer_calls) == 1
        from pipeline.batch_evaluate import PROVIDER_DEFAULTS
        # The letter's caller drafts the answers too, so its line counts both.
        assert kit.spent == [("gemini", PROVIDER_DEFAULTS["gemini"], n) for n in (1, 2)]
        state = kit.state(kit.row())
        key = kit_files.kit_key(LINKEDIN, "Engineer")
        assert state["built"] is True and state["built_at"]
        assert state["resume"] == {"state": "tailored", "label": "Tailored résumé", "note": "",
                                   "url": f"/api/kit/file/{key}/resume"}
        assert state["cover"] == {"state": "ready", "text": kit.cover_answer, "note": "",
                                  "url": f"/api/kit/file/{key}/cover"}
        assert state["jd_note"] == both

    def test_a_current_kit_is_kept_without_spending(self, kit):
        kit.build(kit.row())
        for seen in (kit.resume_calls, kit.cover_calls, kit.spent, kit.steps, kit.fetches):
            seen.clear()
        out = kit.build(kit.row())
        assert out["resume"] == "tailored" and out["cover"] == "ready"
        assert kit.resume_calls == kit.cover_calls == kit.spent == kit.fetches == []
        assert apply_kit.STEP_DESCRIPTION not in kit.steps       # nothing to write, nothing read

    def test_force_rebuilds_only_what_it_names(self, kit):
        kit.build(kit.row())
        kit.resume_calls.clear(), kit.cover_calls.clear()
        kit.build(kit.row(), force_resume=True)
        assert len(kit.resume_calls) == 1 and kit.cover_calls == []
        kit.build(kit.row(), force_cover=True)
        assert len(kit.resume_calls) == 1 and len(kit.cover_calls) == 1

    @pytest.mark.parametrize("score, notes, note", [
        ("3.5/5", f"{LINKEDIN} — fair", "below"),
        ("4.7/5", f"{LINKEDIN} — Decision: Skip", "skip"),
    ])
    def test_held_back_by_the_line_nothing_is_spent(self, kit, score, notes, note):
        r = kit.row(score=score, notes=notes)
        out = kit.build(r)
        assert out["resume"] == "untailored" and out["cover"] == "none"
        assert kit.resume_calls == kit.cover_calls == kit.spent == kit.fetches == []
        expected = (apply_kit.SKIP_NOTE if note == "skip"
                    else apply_kit._below_note(3.5, apply_kit.tailor_line()))
        assert out["notes"] == [expected]
        state = kit.state(r)
        assert state["tailor_anyway"] is True and state["line_note"] == expected
        key = kit_files.kit_key(LINKEDIN, "Engineer")
        assert state["resume"] == {"state": "untailored", "label": "Your résumé (not tailored)",
                                   "note": "", "url": f"/api/kit/file/{key}/base-resume"}
        assert state["cover"]["state"] == "none" and state["cover"]["note"] == ""
        assert state["skip_decided"] is (note == "skip")

    def test_tailor_anyway_unlocks_both(self, kit):
        r = kit.row(score="3.5/5")
        out = kit.build(r, tailor_below_line=True)
        assert out["resume"] == "tailored" and out["cover"] == "ready"
        assert len(kit.resume_calls) == 1 and len(kit.cover_calls) == 1
        state = kit.state(r)
        assert state["tailor_anyway"] is False and state["line_note"] == ""
        assert state["below_line"] is True

    @pytest.mark.parametrize("hosted", [False, True])
    def test_without_libreoffice_everything_but_the_tailored_pdf(self, kit, monkeypatch,
                                                                 hosted):
        monkeypatch.setattr(resume_content, "render_tools_missing",
                            lambda: resume_content.NO_SOFFICE)
        out = kit.build(kit.row(), hosted=hosted)
        assert out["resume"] == "untailored" and out["cover"] == "ready"
        assert kit.resume_calls == [] and len(kit.cover_calls) == 1       # nothing paid for it
        state = kit.state(kit.row(), hosted=hosted)
        assert state["resume"]["state"] == "untailored" and state["resume"]["url"]
        if hosted:
            assert state["resume"]["note"] == apply_kit._HOSTED_NO_PDF
            assert "LibreOffice" not in state["resume"]["note"]
        else:
            assert state["resume"]["note"].startswith("LibreOffice isn't installed")
        assert state["answers"] and state["posting_url"] == LINKEDIN

    @pytest.mark.parametrize("hosted", [False, True])
    def test_the_note_goes_once_libreoffice_is_installed(self, kit, monkeypatch, hosted):
        """kit.json used to keep the sentence, so a kit built without
        LibreOffice told the person to ask for it long after it was there."""
        missing = [resume_content.NO_SOFFICE]
        monkeypatch.setattr(resume_content, "render_tools_missing", lambda: missing[0])
        kit.build(kit.row(), hosted=hosted)
        said = kit.state(kit.row(), hosted=hosted)["resume"]["note"]
        assert said == apply_kit._resume_failed(resume_content.NO_SOFFICE, hosted=hosted)
        record = kit_files.read_kit_json(kit_files.kit_dir(kit.co, LINKEDIN, "Engineer"))
        assert record["resume_why"] == resume_content.NO_SOFFICE
        assert not any(isinstance(v, str) and v.endswith(".") for v in record.values())
        missing[0] = resume_content.NO_PDF_TOOLS                     # one tool, then another
        assert kit.state(kit.row(), hosted=hosted)["resume"]["note"] == apply_kit._resume_failed(
            resume_content.NO_PDF_TOOLS, hosted=hosted)
        missing[0] = ""                                              # installed
        assert kit.state(kit.row(), hosted=hosted)["resume"]["note"] == apply_kit.NOT_BUILT_RESUME

    def test_a_note_is_worded_for_whoever_reads_it(self, kit, monkeypatch):
        """Recorded as a code, a reason a local build met is said in hosted
        words to the owner, and the reverse."""
        monkeypatch.setattr(resume_content, "render_tools_missing",
                            lambda: resume_content.NO_SOFFICE)
        kit.cover_answer = ValueError("down")
        kit.build(kit.row(), hosted=False)
        owner = kit.state(kit.row(), hosted=True)
        assert owner["resume"]["note"] == apply_kit._HOSTED_NO_PDF
        assert owner["cover"]["note"] == apply_kit._COVER_FAILED + apply_kit._HOSTED_ASK
        assert kit.state(kit.row(), hosted=False)["cover"]["note"] == apply_kit._COVER_FAILED

    @pytest.mark.parametrize("resume_ok, cover_ok", [(True, True), (True, False),
                                                     (False, True), (False, False)])
    def test_only_parts_written_from_the_evaluation_are_said_to_be(self, kit, monkeypatch,
                                                                   resume_ok, cover_ok):
        """It used to say "the résumé and the letter were written from its
        evaluation alone" whenever no description was read, made or not."""
        if not resume_ok:
            monkeypatch.setattr(resume_content, "render_tools_missing",
                                lambda: resume_content.NO_SOFFICE)
        if not cover_ok:
            kit.cover_answer = ValueError("down")
        out = kit.build(kit.row())
        note = apply_kit.report_only_note(resume_ok, cover_ok)
        assert (note in out["notes"]) is bool(note)
        assert kit.state(kit.row())["jd_note"] == note
        if resume_ok and cover_ok:
            assert note.endswith("the résumé and the cover letter were written from its "
                                 "evaluation alone.")
        elif resume_ok or cover_ok:
            assert " and " not in note and "was written" in note
        else:
            assert note == ""

    def test_a_part_kept_keeps_where_it_was_written_from(self, kit):
        """A later build that writes the letter from a description it has now
        found keeps the résumé's own record when the résumé could not be made
        again: it was still written blind."""
        kit.build(kit.row())
        kit_files.save_jd(kit.co, LINKEDIN, "Engineer", "THE DESCRIPTION, FOUND SINCE")
        kit.build_why = resume_content.RENDER_FAILED
        out = kit.build(kit.row())
        assert out["jd_source"] == cover_letters.JD_SAVED
        state = kit.state(kit.row())
        assert (state["resume"]["state"], state["resume"]["note"]) == ("stale", apply_kit.STALE_BLIND)
        assert (state["cover"]["state"], state["cover"]["note"], state["jd_note"]) == ("ready", "", "")

    def test_parts_written_blind_are_made_again_once_the_description_is_here(self, kit):
        row = kit.row()
        kit.build(row)
        assert kit.state(row)["jd_note"] == apply_kit.report_only_note(True, True)
        assert not apply_kit.would_spend(kit.co, row)
        kit_files.save_jd(kit.co, LINKEDIN, "Engineer", "THE DESCRIPTION, FOUND SINCE")
        state = kit.state(row)
        assert [state[p]["note"] for p in ("resume", "cover")] == [apply_kit.STALE_BLIND] * 2
        assert state["jd_note"] == "" and apply_kit.would_spend(kit.co, row)
        kit.build(row)
        for calls in (kit.resume_calls, kit.cover_calls, kit.answer_calls):
            assert len(calls) == 2 and "FOUND SINCE" in calls[1]
        assert not apply_kit.would_spend(kit.co, row)

    def test_a_changed_cv_writes_the_letter_again(self, kit):
        row = kit.row()
        kit.build(row)
        (kit.co / "cv.md").write_text("# Pat Doe\nCut churn 40%.", encoding="utf-8")
        assert kit.state(row)["cover"]["note"] == apply_kit.STALE_COVER
        kit.build(row)
        assert len(kit.cover_calls) == 2 and "40%" in kit.cover_calls[1]

    def test_a_markdown_resume_note_follows_what_is_on_disk(self, kit, fake_soffice,
                                                            monkeypatch):
        """The person's own résumé is judged as it is now: one uploaded, or
        rendered, since the build is no longer said to be missing."""
        fake_soffice(available=False)
        missing = [resume_content.NO_SOFFICE]
        monkeypatch.setattr(resume_content, "render_tools_missing", lambda: missing[0])
        (kit.root / "resumes" / "resume.pdf").unlink()
        (kit.root / "resumes" / "resume.md").write_text("# Pat Doe\n", encoding="utf-8")
        kit.build(kit.row(score="2.0/5"), hosted=True)
        assert kit.state(kit.row(score="2.0/5"), hosted=True)["resume"] == {
            "state": "none", "label": "No résumé file", "note": apply_kit._HOSTED_MD_NO_PDF,
            "url": None}
        missing[0] = ""
        assert kit.state(kit.row(score="2.0/5"), hosted=True)["resume"]["note"] == (
            apply_kit._MD_NOT_YET)
        (kit.root / "resumes" / "resume.docx").write_bytes(b"PK")          # an export beside it
        resume = kit.state(kit.row(score="2.0/5"), hosted=True)["resume"]
        assert resume["state"] == "untailored" and resume["note"] == apply_kit._MD_NOT_YET_EXPORT

    @pytest.mark.parametrize("hosted", [False, True])
    def test_a_markdown_resume_that_would_not_render_says_so(self, kit, monkeypatch, capsys,
                                                            hosted):
        """With the tools there, a render that failed is said as one — and
        why, which names files on this disk, goes to the log only."""
        from pipeline import resume_markdown
        monkeypatch.setattr(resume_markdown, "render_base_pdf",
                            lambda md, out: (None, "soffice exited 1 on /srv/x.docx"))
        (kit.root / "resumes" / "resume.pdf").unlink()
        (kit.root / "resumes" / "resume.md").write_text("# Pat Doe\n", encoding="utf-8")
        out = kit.build(kit.row(score="2.0/5"), hosted=hosted)
        state = kit.state(kit.row(score="2.0/5"), hosted=hosted)
        assert state["resume"]["note"] == apply_kit._MD_FAILED[hosted]
        assert apply_kit._MD_FAILED[hosted] in out["notes"]
        assert "/srv/x.docx" in capsys.readouterr().out
        assert "/srv" not in json.dumps(state) + json.dumps(out)

    def test_no_profile_spends_nothing_and_says_setups_sentence(self, kit):
        from pipeline.app import features
        (kit.co / "cv.md").unlink()
        (kit.co / "config" / "profile.yml").unlink()
        for hosted in (False, True):
            out = kit.build(kit.row(), hosted=hosted)
            assert out == {"built": False, "resume": "none", "cover": "none", "jd_source": "",
                           "notes": [features.profile_gap(kit.co, hosted=hosted).message]}
        assert kit.resume_calls == kit.cover_calls == kit.spent == kit.fetches == []
        assert not (kit.co / kit_files.KITS_DIR).exists()

    def test_an_add_job_description_is_the_one_used(self, kit):
        kit_files.save_jd(kit.co, LINKEDIN + "/?trackingId=x", "Engineer", "THE SAVED DESCRIPTION")
        out = kit.build(kit.row())
        assert out["jd_source"] == cover_letters.JD_SAVED and out["notes"] == []
        assert "THE SAVED DESCRIPTION" in kit.cover_calls[0]
        assert "THE SAVED DESCRIPTION" in kit.resume_calls[0]
        assert kit.fetches == []

    @pytest.mark.parametrize("hosted", [False, True])
    def test_a_fetched_description_is_kept_and_a_hosted_fetch_is_guarded(self, kit, monkeypatch,
                                                                         hosted):
        def fetch(url, timeout=8, *, public_only=False):
            kit.fetches.append(public_only)
            return "active", "", "<body>A LIVE POSTING'S DESCRIPTION</body>"
        monkeypatch.setattr("pipeline.screen.fetch_and_classify", fetch)
        out = kit.build(kit.row(), hosted=hosted, public_only=hosted)
        assert out["jd_source"] == cover_letters.JD_FETCHED and kit.fetches == [hosted]
        assert "A LIVE POSTING'S DESCRIPTION" in kit_files.read_jd(kit.co, LINKEDIN, "Engineer")
        assert kit.state(kit.row())["jd_source"] == cover_letters.JD_FETCHED

    def test_a_long_fetched_description_is_saved_whole_and_cut_in_the_prompts(self, kit,
                                                                              monkeypatch):
        body = "<body>" + "duty " * 1500 + "AN RN LICENCE AT THE END</body>"
        monkeypatch.setattr("pipeline.screen.fetch_and_classify",
                            lambda *a, **k: ("active", "", body))
        kit.build(kit.row())
        assert "AN RN LICENCE AT THE END" in kit_files.read_jd(kit.co, LINKEDIN, "Engineer")
        for prompt in kit.resume_calls + kit.cover_calls:
            assert "duty" in prompt and "AN RN LICENCE AT THE END" not in prompt

    def test_a_failed_letter_is_a_sentence_and_the_rest_stands(self, kit, capsys):
        kit.cover_answer = ValueError("PROVIDER SAYS: invalid request for key AIza-secret")
        out = kit.build(kit.row(), hosted=True)
        assert out["resume"] == "tailored" and out["cover"] == "none"
        said = json.dumps(out) + json.dumps(kit.state(kit.row(), hosted=True))
        assert "PROVIDER SAYS" not in said and "AIza" not in said
        # Only the résumé was written, so only it is said to come from the
        # evaluation alone.
        assert out["notes"] == [apply_kit._COVER_FAILED + apply_kit._HOSTED_ASK,
                                apply_kit.report_only_note(resume=True, cover=False)]
        assert "PROVIDER SAYS: invalid request" in capsys.readouterr().out   # the log has it
        assert len(kit.spent) == 2                    # the failed request was still paid for

    @pytest.mark.parametrize("why", [resume_content.CALL_FAILED, resume_content.NOT_JSON,
                                     f"{resume_content.SPILLED} 2 pages",
                                     resume_content.RENDER_FAILED])
    def test_each_failed_resume_is_a_sentence_and_the_own_resume_is_offered(self, kit, why):
        kit.build_why = why
        out = kit.build(kit.row(), hosted=True)
        assert out["resume"] == "untailored"
        assert out["notes"][0] == apply_kit._resume_failed(why, hosted=True)
        assert why not in out["notes"][0]

    def test_two_roles_at_one_company_are_two_kits(self, kit):
        a = kit.row(role="Backend Engineer", notes=f"{LINKEDIN} — x")
        b = kit.row(role="Data Engineer", notes="https://www.linkedin.com/jobs/view/2 — y", n=2)
        kit.build(a), kit.build(b)
        files_a, files_b = apply_kit.current_files(kit.co, a), apply_kit.current_files(kit.co, b)
        assert files_a["resume"] != files_b["resume"] and files_a["cover"] != files_b["cover"]
        assert all(p.is_file() for p in (*files_a.values(), *files_b.values()))

    def test_a_shared_careers_page_does_not_hand_one_role_the_others_files(self, kit):
        a = kit.row(role="Backend Engineer", notes=f"{CAREERS} — x")
        b = kit.row(role="Data Engineer", notes=f"{CAREERS} — y", n=2)
        kit.build(a)
        assert apply_kit.current_files(kit.co, b) == {"resume": None, "cover": None}
        state = kit.state(b)
        assert state["resume"]["state"] == "untailored" and state["cover"]["state"] == "none"

    def test_each_opening_on_a_careers_page_is_tailored_to_its_own_description(self, kit):
        """Two Add-Jobs pasting two descriptions against one careers page used
        to keep one jd.txt, so the first role's kit was paid for and tailored
        to the second one's posting, and read the second one's build record."""
        a = kit.row(role="Backend Engineer", notes=f"{CAREERS} — x")
        b = kit.row(role="Data Engineer", notes=f"{CAREERS}/ — y", n=2)
        kit_files.save_jd(kit.co, CAREERS, "Backend Engineer", "BACKEND POSTING")
        kit_files.save_jd(kit.co, CAREERS + "/", "Data Engineer", "DATA POSTING")
        kit.build(b)
        state_a = kit.state(a)
        assert state_a["built"] is False and state_a["key"] != kit.state(b)["key"]
        kit.resume_calls.clear(), kit.cover_calls.clear()
        out = kit.build(a)
        assert out["jd_source"] == cover_letters.JD_SAVED
        assert "BACKEND POSTING" in kit.resume_calls[0] and "BACKEND POSTING" in kit.cover_calls[0]
        assert "DATA POSTING" not in kit.resume_calls[0] + kit.cover_calls[0]
        files_a, files_b = apply_kit.current_files(kit.co, a), apply_kit.current_files(kit.co, b)
        assert files_a["cover"] != files_b["cover"] and all(files_b.values())

    def test_a_markdown_resume_a_hosted_board_cannot_render(self, kit, fake_soffice, monkeypatch):
        fake_soffice(available=False)
        monkeypatch.setattr(resume_content, "render_tools_missing",
                            lambda: resume_content.NO_SOFFICE)
        (kit.root / "resumes" / "resume.pdf").unlink()
        (kit.root / "resumes" / "resume.md").write_text("# Pat Doe\n", encoding="utf-8")
        out = kit.build(kit.row(), hosted=True)
        assert out["resume"] == "none"
        assert out["notes"][0] == apply_kit._HOSTED_NO_PDF_AT_ALL
        assert "Install" not in json.dumps(out)
        assert kit.state(kit.row(), hosted=True)["resume"]["state"] == "none"

    def test_kit_json_is_written_atomically_with_what_the_page_needs(self, kit, monkeypatch):
        seen = []
        real = kit_files.write_kit_json
        monkeypatch.setattr(kit_files, "write_kit_json",
                            lambda folder, d: seen.append(d) or real(folder, d))
        kit.build(kit.row())
        [record] = seen
        assert record["company"] == "Acme" and record["url"] == LINKEDIN
        assert record["resume"] == "tailored" and record["cover"] == "ready"


class TestWouldSpend:
    """What the kit route asks before refusing a blocking gap: the same plan
    the build follows."""

    def test_a_kit_not_built_spends(self, kit):
        assert apply_kit.would_spend(kit.co, kit.row()) is True

    def test_a_current_kit_does_not_unless_forced(self, kit):
        kit.build(kit.row())
        assert apply_kit.would_spend(kit.co, kit.row()) is False
        assert apply_kit.would_spend(kit.co, kit.row(), force_cover=True) is True
        assert apply_kit.would_spend(kit.co, kit.row(), force_resume=True) is True

    @pytest.mark.parametrize("score, notes", [("2.0/5", f"{LINKEDIN} — x"),
                                              ("4.8/5", f"{LINKEDIN} — Decision: Skip")])
    def test_a_held_back_role_does_not_until_tailored_anyway(self, kit, score, notes):
        r = kit.row(score=score, notes=notes)
        assert apply_kit.would_spend(kit.co, r) is False
        assert apply_kit.would_spend(kit.co, r, tailor_below_line=True) is True

    def test_a_resume_the_server_cannot_render_is_no_spend(self, kit, monkeypatch):
        """build_resume asks for LibreOffice before the model: with the letter
        current, a build that could only re-try the résumé calls nothing."""
        monkeypatch.setattr(resume_content, "render_tools_missing",
                            lambda: resume_content.NO_SOFFICE)
        kit.build(kit.row())
        kit.cover_calls.clear()
        assert apply_kit.would_spend(kit.co, kit.row()) is False
        kit.build(kit.row())
        assert kit.cover_calls == [] and kit.resume_calls == []

    def test_no_posting_spends_nothing(self, kit):
        assert apply_kit.would_spend(kit.co, kit.row(notes="no link")) is False


# ── downloads ────────────────────────────────────────────────────────────────

class TestKitFile:
    def test_each_kind_by_key(self, kit):
        kit.build(kit.row())
        key = kit_files.kit_key(LINKEDIN, "Engineer")
        folder = kit.co / kit_files.KITS_DIR / key
        assert apply_kit.kit_file(kit.co, kit.root, key, "resume", owner=True) == (
            folder / "resume.pdf", "application/pdf", "Pat Doe - Resume.pdf")
        assert apply_kit.kit_file(kit.co, kit.root, key, "cover", owner=True) == (
            folder / "cover.md", "text/plain; charset=utf-8", "Pat Doe - Cover letter (Acme).txt")
        assert apply_kit.kit_file(kit.co, kit.root, key, "base-resume", owner=True) == (
            (kit.root / "resumes" / "resume.pdf").resolve(), "application/pdf",
            "Pat Doe - Resume.pdf")

    @pytest.mark.parametrize("key, kind", [
        ("0123456789abcdef", "resume"),            # a kit key no kit has
        ("../../../etc", "resume"), ("", "cover"),
        (None, "cover"),
        ("KIT", "base-resume"),
    ])
    def test_no_kit_no_file(self, kit, key, kind):
        kit.build(kit.row())
        assert apply_kit.kit_file(kit.co, kit.root, key, kind, owner=False) is None

    def test_an_unknown_kind_or_a_missing_file_is_none(self, kit):
        kit.build(kit.row(score="2.0/5"))               # below the line: no résumé, no letter
        key = kit_files.kit_key(LINKEDIN, "Engineer")
        for kind in ("resume", "cover", "jd", "kit.json", "../cv.md"):
            assert apply_kit.kit_file(kit.co, kit.root, key, kind, owner=False) is None

    def test_a_hosted_owners_own_resume_must_be_in_the_checkout(self, kit, tmp_path,
                                                                monkeypatch):
        kit.build(kit.row())
        elsewhere = tmp_path / "elsewhere.pdf"
        elsewhere.write_bytes(b"%PDF")
        monkeypatch.setenv("RESUME_PATH", str(elsewhere))
        key = kit_files.kit_key(LINKEDIN, "Engineer")
        assert apply_kit.kit_file(kit.co, kit.root, key, "base-resume", owner=True) is None
        assert apply_kit.kit_file(kit.co, kit.root, key, "base-resume",
                                  owner=False)[0] == elsewhere

    @pytest.mark.parametrize("suffix, media", [
        (".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        (".odt", "application/vnd.oasis.opendocument.text"),
    ])
    def test_the_own_resume_by_its_type(self, kit, suffix, media):
        kit.build(kit.row())
        (kit.root / "resumes" / "resume.pdf").unlink()
        (kit.root / "resumes" / f"resume{suffix}").write_bytes(b"PK")
        _, got, name = apply_kit.kit_file(kit.co, kit.root, kit_files.kit_key(LINKEDIN, "Engineer"),
                                          "base-resume", owner=False)
        assert got == media and name == f"Pat Doe - Resume{suffix}"


@pytest.mark.parametrize("kind, name, company, expected", [
    ("resume", "Pat Doe", "Acme", "Pat Doe - Resume.pdf"),
    ("base-resume", "Pat Doe", "", "Pat Doe - Resume.pdf"),
    ("cover", "Pat Doe", "Acme/Globex: Inc", "Pat Doe - Cover letter (Acme Globex Inc).txt"),
    ("cover", "Pat Doe", "", "Pat Doe - Cover letter.txt"),
    ("resume", "", "Acme", "Resume.pdf"),
    ("cover", "  ", "Acme", "Cover letter.txt"),
    ("resume", 'Pat "the" Doe\n', "", "Pat the Doe - Resume.pdf"),
])
def test_download_names(kind, name, company, expected):
    suffix = ".txt" if kind == "cover" else ".pdf"
    assert apply_kit.download_name(kind, full_name=name, company=company,
                                   suffix=suffix) == expected


def test_the_prompt_files_are_this_postings(kit):
    """The per-role hand-off names the kit's files for THIS row, never another
    role's at the same company (it used to look a résumé up by company)."""
    a = kit.row(role="Backend Engineer", notes=f"{LINKEDIN} — x")
    b = kit.row(role="Data Engineer", notes="https://www.linkedin.com/jobs/view/2 — y", n=2)
    kit.build(a)
    assert apply_kit.current_files(kit.co, b) == {"resume": None, "cover": None}
    files = apply_kit.current_files(kit.co, a)
    assert files["resume"].parent.name == kit_files.kit_key(LINKEDIN, "Engineer")
    assert apply_kit.current_files(kit.co, kit.row(notes="no link")) == {
        "resume": None, "cover": None}


# ── what helps decide ────────────────────────────────────────────────────────

class TestWhatHelpsDecide:
    REPORT = ("# Evaluacion: Acme - Engineer\n\n## Machine Summary\n\n```yaml\nfinal_decision: Consider\n"
              "hard_stops: []\nsoft_gaps: [No SQL.]\ntop_strengths: [Churn work.]\n```\n\n"
              "## A) Resumen\n| Pay | $90,000 |\n")

    def _found(self, kit, status, **kw):
        row = kit.row()
        employer_posting._save(kit.co, apply_kit.job_for_row(row), employer_posting.Posting(
            status, checked="2026-12-02T10:00:00+00:00", **kw))
        return kit.state(row)

    def test_the_facts_are_the_rows_own_report_and_need_no_build(self, kit):
        (kit.co / "reports" / "001-x.md").write_text(self.REPORT, encoding="utf-8")
        state = kit.state(kit.row())
        assert state["built"] is False
        assert state["facts"] == {"decision": "Consider", "pay": "$90,000", "fits": ["Churn work."],
                                  "concern": "No SQL.", "blocker": False}
        assert kit.state(kit.row(n=2))["facts"]["pay"] == ""        # its own, not row 1's

    def test_the_employers_link_only_when_it_is_the_same_job(self, kit):
        assert kit.state(kit.row())["employer"] == {}               # never looked up
        url = "https://careers.acme.example/1"
        state = self._found(kit, employer_posting.CONFIRMED, url=url, reason="Found.")
        assert state["employer"] == {"url": url, "closed": False, "note": "",
                                     "checked": "2026-12-02"}
        state = self._found(kit, employer_posting.UNSURE, maybe=url, reason="Its title differs.")
        assert state["employer"]["url"] == "" and state["employer"]["closed"] is False
        assert self._found(kit, employer_posting.CLOSED, maybe=url)["employer"]["closed"] is True
        state = self._found(kit, employer_posting.NOT_LISTED, reason="Its job list doesn't have it.")
        assert state["employer"]["note"] == "Its job list doesn't have it."

    @pytest.mark.parametrize("company, jd, warned", [
        ("Acme", "We build tools.", False), ("Acme", "", False),
        ("Example Staffing", "We build tools.", True),
        ("Acme", "Our client needs an engineer.", True)])
    def test_a_recruiter_naming_no_employer_is_said(self, kit, company, jd, warned):
        kit_files.save_jd(kit.co, LINKEDIN, "Engineer", jd)
        assert bool(kit.state(kit.row(company=company))["ask_first"]) is warned


@pytest.mark.employer_lookup
class TestTheEmployerIsLookedUp:
    @pytest.fixture
    def asked(self, monkeypatch):
        asked = []

        def find(career_ops, jobs, areas, *, fetch, public_only=False):
            asked.append(([j.url for j in jobs], fetch))
            employer_posting._save(career_ops, jobs[0], employer_posting.Posting(
                employer_posting.CONFIRMED, url="https://careers.acme.example/1",
                checked="2026-12-02T10:00:00+00:00"))
        monkeypatch.setattr(employer_posting, "find", find)
        return asked

    def test_a_build_looks_and_the_kit_says(self, kit, asked):
        kit.build(kit.row())
        # The description is the build's own to fetch, once.
        assert asked == [([LINKEDIN], False)]
        assert kit.state(kit.row())["employer"]["url"] == "https://careers.acme.example/1"

    def test_a_form_found_by_the_build_itself_is_read_with_the_postings_rules(self, kit, monkeypatch):
        """The kit was current until the lookup found a form that publishes its questions.
        The description is read for them, since it may bar answers from an AI."""
        row, form = kit.row(), "https://job-boards.greenhouse.io/acme/jobs/1"
        kit_files.save_jd(kit.co, LINKEDIN, "Engineer", "THE DESCRIPTION")
        kit.build(row)
        monkeypatch.setattr(employer_posting, "find", lambda co, jobs, *a, **k: employer_posting._save(
            co, jobs[0], employer_posting.Posting(employer_posting.CONFIRMED, url=form,
                                                  checked="2026-12-02T10:00:00+00:00")))
        kit.build(row)
        assert len(kit.answer_calls) == 2 and "THE DESCRIPTION" in kit.answer_calls[1]
        assert len(kit.resume_calls) == len(kit.cover_calls) == 1
        assert not apply_kit.would_spend(kit.co, row)        # that form was tried: not asked for again

    def test_a_failed_lookup_costs_the_kit_nothing(self, kit, monkeypatch, capsys):
        def broken(*a, **k):
            raise RuntimeError("no answer")
        monkeypatch.setattr(employer_posting, "find", broken)
        out = kit.build(kit.row())
        assert out["built"] and out["resume"] == "tailored" and out["cover"] == "ready"
        assert "was not looked up (RuntimeError: no answer)" in capsys.readouterr().out

    def test_a_hosted_owners_link_is_checked_first(self, kit, asked):
        row = kit.row(notes="http://127.0.0.1:8080/jobs/1 — x")
        kit.build(row, hosted=True, public_only=True)
        assert asked == []
