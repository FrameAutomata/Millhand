"""pipeline/second_look.py (#299): a second, blind judgement of the top-scoring
roles. Every model here is a stand-in: a fake caller, or the `claude` stub."""

import json
import re
from pathlib import Path

import pytest

from pipeline import batch_evaluate, cover_letters, kit_files, second_look
from pipeline._batch_common import PlanLimitReached, SCORE_BANDS, atomic_write_text

# Alphabetical order is the reverse of the first scores' order, so a test can
# tell the two apart.
FIRST_SCORES = {"Apexon": "4.17", "Bellwether": "4.51", "Cobalt": "4.73"}
NAMES = list(FIRST_SCORES)
REPORT_SECRET = "REPORT-ONLY-WORDS"


def _url(company):
    return f"https://www.linkedin.com/jobs/view/{1000 + NAMES.index(company)}"


def _report(company, decision="Apply", stops="[]"):
    return (f"# Evaluacion: {company}\n\n{REPORT_SECRET}\n\n## Machine Summary\n\n```yaml\n"
            f"final_decision: {decision}\nscore: {FIRST_SCORES[company]}\n"
            f"hard_stops: {stops}\n```\n")


def _tracker(co, report_of=None):
    rows = ["| # | Date | Company | Role | Score | Status | PDF | Report | Notes |",
            "|---|------|---------|------|-------|--------|-----|--------|-------|"]
    for i, company in enumerate(NAMES, 1):
        num = (report_of or {}).get(company, i)
        rows.append(f"| {i} | 2026-06-01 | {company} | Coordinator | {FIRST_SCORES[company]}/5 "
                    f"| Evaluated | ❌ | [{num:03d}](reports/{num:03d}-x.md) | {_url(company)} |")
        atomic_write_text(co / "reports" / f"{num:03d}-x.md", _report(company))
    atomic_write_text(co / "data" / "applications.md", "\n".join(rows) + "\n")


@pytest.fixture
def co(tmp_path, monkeypatch):
    co = tmp_path / "career-ops"
    atomic_write_text(co / "cv.md", "Jane Roe. Ran community programs for five years.\n")
    atomic_write_text(co / "config" / "profile.yml",
                      "candidate:\n  full_name: Jane Roe\n"
                      "voluntary_disclosures:\n  gender: Female\n")
    monkeypatch.setenv("HANDOFF_OUT_DIR", str(tmp_path / "handoff"))
    _tracker(co)
    for company in NAMES:
        assert kit_files.save_jd(co, _url(company), "Coordinator",
                                 f"DESCRIPTION OF {company}. Coordinate outreach.")
    monkeypatch.setattr("pipeline.screen.fetch_and_classify",
                        lambda *a, **k: pytest.fail("a description was fetched"))
    return co


class Model:
    """A caller: judges by the company named in the message, ranks as told."""

    def __init__(self, scores=None, *, order=None, fail=None):
        self.scores = scores or {}
        self.order, self.fail = order, fail or {}
        self.calls = []

    @property
    def judged(self):
        return [u for s, u in self.calls if not s.startswith(second_look.RANK_SYSTEM)]

    def __call__(self, system, user):
        self.calls.append((system, user))
        if system.startswith(second_look.RANK_SYSTEM):
            count = user.count("=== ROLE ")
            order = self.order or range(1, count + 1)
            return json.dumps({"order": [{"id": n, "why": f"why {n}"} for n in order]})
        company = re.search(r"^Company: (.+)$", user, re.M).group(1)
        if company in self.fail:
            raise self.fail[company]
        return json.dumps({"score": self.scores.get(company, 4.0), "verdict": "apply",
                           "evidence": ["outreach experience"], "hard_stops": [],
                           "check_first": ["office days"]})


@pytest.fixture
def use(monkeypatch):
    def install(model):
        monkeypatch.setenv("BATCH_PROVIDER", "ollama")
        monkeypatch.setattr(second_look, "_unusable", lambda provider: None)
        monkeypatch.setattr(second_look, "_build_caller", lambda provider, m: model)
        monkeypatch.setattr(second_look, "WORKERS", 1)
        return model
    return install


def _run(co, **kwargs):
    return second_look.run(co, out_dir=co.parent / "summaries", **kwargs)


def _stored(co, company):
    path = kit_files.kit_dir(co, _url(company), "Coordinator") / kit_files.SECOND_LOOK_JSON
    return json.loads(path.read_text(encoding="utf-8"))


class TestBlind:
    def test_no_prompt_holds_the_first_score_or_the_report(self, co, use):
        model = use(Model())
        _run(co)
        assert len(model.calls) == len(NAMES) + 1
        for system, user in model.calls:
            for text in (system, user):
                assert REPORT_SECRET not in text
                assert not [s for s in FIRST_SCORES.values() if s in text]
                assert "Female" not in text

    def test_the_judge_reads_the_profile_bands_and_description(self, co, use):
        model = use(Model())
        _run(co, limit=1)
        (system, user), = model.calls      # one role needs no ranking call
        assert "Ran community programs" in system
        assert all(meaning in system for _, meaning, _ in SCORE_BANDS)
        assert "DESCRIPTION OF Cobalt" in user

    def test_the_board_location_and_pay_come_from_the_queue(self, co, use):
        atomic_write_text(co / "batch" / "batch-input.tsv",
                          f"id\turl\tsource\tnotes\n7\t{_url('Cobalt')}\tlinkedin\tx\n")
        atomic_write_text(co / "batch" / "jds" / "7.board.json", json.dumps(
            {"url": _url("Cobalt"), "location": "Dallas, TX", "min_amount": 60000,
             "currency": "USD"}))
        model = use(Model())
        _run(co, limit=1)
        assert "**Location (job board):** Dallas, TX" in model.calls[0][1]
        assert "60,000" in model.calls[0][1]

    def test_the_ranking_is_given_the_roles_in_a_neutral_order(self, co, use):
        model = use(Model({"Apexon": 2.0, "Cobalt": 5.0}))
        _run(co)
        assert re.findall(r'"company": "(\w+)"', model.calls[-1][1]) == NAMES


class TestResults:
    def test_stored_in_the_kit_and_summarised_with_the_disagreements(self, co, use):
        model = use(Model({"Apexon": 3.1}, order=[3, 1, 2]))
        out = _run(co)
        stored = _stored(co, "Apexon")
        assert (stored["score"], stored["model"], stored["report_num"]) == (3.1, "qwen2.5:32b", "001")
        text = out.summary.read_text(encoding="utf-8")
        assert "score: 4.2 at first, 3.1 now" in text
        order = text.split("## Order to apply in")[1].split("## Role by role")[0]
        assert order.index("Cobalt") < order.index("Apexon") < order.index("Bellwether")
        assert "why 3" in order

    def test_the_tracker_and_overrides_are_never_written(self, co, use):
        from pipeline.app import data
        tracker = co / "data" / "applications.md"
        before = tracker.read_bytes()
        use(Model({"Apexon": 1.0}))
        _run(co)
        assert tracker.read_bytes() == before
        assert data.load_status_overrides() == {}

    def test_a_ranking_that_leaves_roles_out_still_lists_them(self, co, use):
        use(Model(order=[2]))
        text = _run(co).summary.read_text(encoding="utf-8")
        assert text.count("not placed by the ranking") == 2

    def test_a_failed_ranking_falls_back_to_the_scores(self, co, use):
        model = Model({"Cobalt": 4.9})
        use(lambda system, user: "no" if system.startswith(second_look.RANK_SYSTEM)
            else model(system, user))
        text = _run(co).summary.read_text(encoding="utf-8")
        assert "Not ranked" in text
        assert "1. **Cobalt" in text

    def test_the_progress_names_no_score_or_order(self, co, use, capsys):
        use(Model({"Apexon": 3.1}, order=[3, 1, 2]))
        _run(co)
        printed = capsys.readouterr().out
        assert "3.1" not in printed and "apply" not in printed
        # Every name shown, alphabetically, and nowhere else: calls go out in
        # the first scores' order.
        assert re.findall("|".join(NAMES), printed) == NAMES


class TestOrder:
    def test_an_out_of_area_role_goes_last_and_says_why(self, co, use, monkeypatch):
        tracker = co / "data" / "applications.md"
        tracker.write_text(tracker.read_text(encoding="utf-8").replace(
            _url("Cobalt"), f"{_url('Cobalt')} — Work location: On-site Chicago, IL"),
            encoding="utf-8")
        config = co.parent / "search.yml"
        config.write_text("searches:\n  - name: local\n    location: Dallas, TX\n",
                          encoding="utf-8")
        monkeypatch.setenv("SEARCH_CONFIG", str(config))
        use(Model(order=[3, 1, 2]))
        text = _run(co).summary.read_text(encoding="utf-8")
        order = text.split("## Order to apply in")[1].split("## Role by role")[0]
        assert order.index("Apexon") < order.index("Bellwether") < order.index("Cobalt")
        assert "out of area — On-site Chicago, IL" in order

    def test_a_hard_stop_caps_the_verdict(self):
        got = second_look.parse_judgement(
            '{"score": 4.8, "verdict": "apply", "hard_stops": ["a licence"]}')
        assert got["verdict"] == "maybe"

    def test_a_decorated_decision_is_read(self, co):
        atomic_write_text(co / "reports" / "001-x.md", _report("Apexon", "Consider (location)"))
        job = next(j for j in second_look.role_select.select(co) if j.company == "Apexon")
        assert second_look.first_evaluation(co, job)["verdict"] == "maybe"

    def test_the_whole_description_is_judged(self, co, use):
        assert kit_files.save_jd(co, _url("Cobalt"), "Coordinator",
                                 "x" * 6000 + " An RN licence is required.")
        model = use(Model())
        _run(co, limit=1)
        assert "An RN licence is required." in model.calls[0][1]


class TestRerun:
    def test_current_results_are_kept(self, co, use):
        use(Model())
        _run(co)
        model = use(Model())
        out = _run(co)
        assert model.judged == [] and len(out.kept) == 3 and len(model.calls) == 1

    def test_force_judges_again(self, co, use):
        use(Model())
        _run(co)
        model = use(Model())
        _run(co, force=True)
        assert len(model.judged) == 3

    def test_a_re_evaluated_role_is_judged_again(self, co, use):
        use(Model())
        _run(co)
        _tracker(co, report_of={"Bellwether": 9})
        model = use(Model())
        _run(co)
        assert len(model.judged) == 1 and "Bellwether" in model.judged[0]


class TestNotJudged:
    def test_a_role_with_no_description_is_not_judged_from_its_report(self, co, use, monkeypatch):
        (kit_files.kit_dir(co, _url("Bellwether"), "Coordinator") / kit_files.JD_TXT).unlink()
        monkeypatch.setattr(cover_letters, "_fetched_jd", lambda url, public_only: "")
        model = use(Model())
        out = _run(co)
        assert len(model.judged) == 2
        assert [job.company for job, _ in out.not_judged] == ["Bellwether"]
        text = out.summary.read_text(encoding="utf-8")
        assert "## Not judged" in text and "Bellwether — Coordinator: no job description" in text

    @pytest.mark.parametrize("url, said", [
        ("https://www.linkedin.com/jobs/view/123", "LinkedIn's page could not be read"),
        ("https://www.indeed.com/viewjob?jk=abc", "Indeed did not give one"),
        ("https://careers.example/1", "only LinkedIn's and Indeed's can be fetched"),
    ])
    def test_the_reason_names_the_job_board(self, url, said):
        assert said in second_look._not_judged_reason(url)

    def test_force_keeps_the_judgement_of_a_role_it_cannot_judge_again(self, co, use, monkeypatch):
        use(Model())
        _run(co)
        (kit_files.kit_dir(co, _url("Bellwether"), "Coordinator") / kit_files.JD_TXT).unlink()
        monkeypatch.setattr(cover_letters, "_fetched_jd", lambda url, public_only: "")
        use(Model())
        _run(co, force=True)
        model = use(Model())
        out = _run(co)
        assert model.judged == [] and len(out.kept) == 3

    def test_an_answer_with_no_verdict_is_that_roles_failure(self, co, use):
        model = Model()
        use(lambda s, u: "I cannot say" if "Company: Apexon" in u else model(s, u))
        out = _run(co)
        assert [job.company for job, _ in out.failed] == ["Apexon"]
        assert len(out.judged) == 2
        assert second_look.current_result(co, out.failed[0][0]) is None


class TestStops:
    def test_a_plan_limit_keeps_what_finished_and_the_next_run_does_the_rest(self, co, use):
        model = use(Model(fail={"Bellwether": PlanLimitReached("plan limit (resets Fri)")}))
        out = _run(co)
        assert out.stopped == "plan limit (resets Fri)"
        assert [job.company for job, _ in out.judged] == ["Cobalt"]
        assert len(model.calls) == 2           # no retry, no third role, no ranking
        assert not (co / "batch" / "batch-api-state.json").exists()
        model = use(Model())
        out = _run(co)
        assert len(model.judged) == 2 and len(out.kept) == 1

    def test_after_a_stopped_force_run_a_plain_run_does_the_rest(self, co, use):
        use(Model())
        _run(co)
        use(Model(fail={"Bellwether": PlanLimitReached("plan limit")}))
        _run(co, force=True)
        model = use(Model())
        _run(co)
        assert len(model.judged) == 2

    def test_three_of_the_same_run_wide_error_stop_the_run(self, co, use, monkeypatch):
        monkeypatch.setitem(FIRST_SCORES, "Dorian", "4.09")
        NAMES.append("Dorian")
        try:
            _tracker(co)
            kit_files.save_jd(co, _url("Dorian"), "Coordinator", "DESCRIPTION OF Dorian")
            bad = batch_evaluate.cli_caller.CliError("invalid api key", status_code=401)
            model = use(Model(fail={name: bad for name in NAMES}))
            out = _run(co)
        finally:
            NAMES.remove("Dorian")
        assert len(model.calls) == batch_evaluate.RUN_STOP_AFTER
        assert out.stopped and not out.ok


class TestInterrupt:
    def test_ctrl_c_under_force_leaves_the_rest_to_a_plain_run(self, co, use):
        use(Model())
        _run(co)
        use(Model(fail={"Apexon": KeyboardInterrupt()}))    # the last sent
        with pytest.raises(KeyboardInterrupt):
            _run(co, force=True)
        model = use(Model())
        _run(co)
        assert len(model.judged) == 1 and "Apexon" in model.judged[0]


class TestTheClaudeProvider:
    def test_it_runs_on_the_plan_with_no_key(self, co, claude_stub, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
        monkeypatch.setenv("BATCH_PROVIDER", "gemini")
        monkeypatch.setenv("BATCH_MODEL", "gemini-3.5-flash-lite")
        claude_stub.set(claude_stub.answer(json.dumps({"score": 4.2, "verdict": "apply"})))
        out = _run(co, provider="claude-code", limit=1)
        assert len(out.judged) == 1
        call, = claude_stub.records()
        # BATCH_MODEL is the evaluation provider's, so not passed to this one.
        assert call["argv"][call["argv"].index("--model") + 1] == "claude-opus-5-6"
        assert "ANTHROPIC_API_KEY" not in call["env"]
        assert "DESCRIPTION OF Cobalt" in call["stdin"]

    def test_batch_model_applies_to_the_evaluations_own_provider(self, monkeypatch):
        monkeypatch.setenv("BATCH_PROVIDER", "claude-code")
        monkeypatch.setenv("BATCH_MODEL", "claude-sonnet-5-6")
        assert second_look._resolve(None, None) == ("claude-code", "claude-sonnet-5-6")
        assert second_look._resolve("claude-code", None) == ("claude-code", "claude-sonnet-5-6")

    def test_a_signed_out_cli_is_an_error_and_judges_nothing(self, co, claude_stub):
        claude_stub.set(auth={"loggedIn": False})
        out = _run(co, provider="claude-code")
        assert "not signed in" in out.error and not out.ok
        assert claude_stub.records() == []


class TestMain:
    def test_the_flags_reach_the_run(self, monkeypatch):
        seen = {}

        def fake(career_ops, **kwargs):
            seen.update(kwargs)
            return second_look.SecondLook()

        monkeypatch.setattr(second_look, "run", fake)
        assert second_look.main(["--limit", "5", "--min-score", "4.5", "--provider",
                                 "claude-code", "--model", "m", "--force"]) == 0
        assert seen == {"limit": 5, "min_score": 4.5, "provider": "claude-code",
                        "model": "m", "force": True}


def test_a_start_over_removes_the_summaries(tmp_path):
    from pipeline.app import reset
    summary = tmp_path / "repo" / "output" / "second-look" / "2026-01-01.md"
    atomic_write_text(summary, "x")
    reset.reset_job_search(tmp_path / "co", tmp_path / "repo", tmp_path / "ui", tmp_path / "bak")
    assert not summary.exists()
