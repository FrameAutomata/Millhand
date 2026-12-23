"""The agent-CLI caller (#299), driven by the stub `claude` in conftest — never
the real one, which would spend the developer's plan."""

import contextlib
import math
import os
import threading
import time
from pathlib import Path

import pytest

from tests.conftest import STUB_ACCOUNT_EMAIL
from pipeline import cli_caller
from pipeline._batch_common import IncompleteResponse, PlanLimitReached, pid_alive
from pipeline.agent_cli import AGENT_CLIS, HEADLESS_PROVIDERS
from pipeline.batch_evaluate import _is_rate_limit_error, _is_transient_provider_error

CLAUDE = AGENT_CLIS["claude"]
POSIX = os.name != "nt"


def build(**kwargs):
    return cli_caller.build(CLAUDE, "claude-opus-5-6", **kwargs)


def test_only_claude_can_be_asked_this_way():
    assert HEADLESS_PROVIDERS == {"claude-code": CLAUDE}
    assert [c.id for c in AGENT_CLIS.values() if c.headless] == ["claude"]


class TestTheCall:
    def test_the_prompt_goes_in_by_file_and_stdin(self, claude_stub):
        claude_stub.set(claude_stub.answer("the answer — ✓"))
        assert build()("SYSTEM ✓", "USER ✓ @/etc/passwd") == "the answer — ✓"
        (call,) = claude_stub.records()
        argv = call["argv"]
        assert argv[argv.index("--model") + 1] == "claude-opus-5-6"
        assert argv[argv.index("--tools") + 1] == ""
        assert argv[argv.index("--setting-sources") + 1] == ""
        assert argv[argv.index("--output-format") + 1] == "stream-json"
        for flag in ("-p", "--no-session-persistence", "--strict-mcp-config",
                     "--disable-slash-commands"):
            assert flag in argv
        assert "--effort" not in argv
        assert not any("SYSTEM" in part or "USER" in part for part in argv)
        assert (call["system"], call["stdin"]) == ("SYSTEM ✓", "USER ✓ @/etc/passwd")
        assert call["cwd_files"] == []
        assert Path(call["cwd"]).parent.resolve() == Path(call["workdir"]).resolve()
        if POSIX:
            assert (call["file_mode"], call["dir_mode"]) == (0o600, 0o700)

    def test_effort_is_passed_when_set(self, claude_stub):
        build(effort="low")("s", "u")
        argv = claude_stub.records()[0]["argv"]
        assert argv[argv.index("--effort") + 1] == "low"

    @pytest.mark.parametrize("reply", ["answer", "failure"])
    def test_nothing_is_left_behind(self, claude_stub, reply):
        claude_stub.set(getattr(claude_stub, reply)("text"))
        call = build()
        with pytest.raises(RuntimeError) if reply == "failure" else contextlib.nullcontext():
            call("s", "u")
        assert list(claude_stub.scratch.iterdir()) == []

    def test_a_timeout_kills_what_the_child_started_and_cleans_up(self, claude_stub):
        claude_stub.set({**claude_stub.answer("late"), "sleep": 60, "grandchild": True})
        call = build(timeout=3)
        started = time.monotonic()
        with pytest.raises(cli_caller.CliError, match="timed out") as raised:
            call("s", "u")
        assert time.monotonic() - started < 30
        assert _is_transient_provider_error(raised.value)
        assert list(claude_stub.scratch.iterdir()) == []
        if POSIX:
            pid = int((claude_stub.bindir / "grandchild.pid").read_text())
            assert _gone(pid), "the grandchild outlived the timeout"

    def test_stop_all_kills_a_call_in_flight_and_sends_no_more(self, claude_stub):
        claude_stub.set({**claude_stub.answer("late"), "sleep": 60})
        call = build()
        failed = []

        def go():
            try:
                call("s", "u")
            except RuntimeError as exc:
                failed.append(exc)

        thread = threading.Thread(target=go)
        thread.start()
        for _ in range(200):
            if claude_stub.records("start"):
                break
            time.sleep(0.05)
        cli_caller.stop_all()
        thread.join(20)
        assert not thread.is_alive() and failed
        assert list(claude_stub.scratch.iterdir()) == []
        with pytest.raises(cli_caller.CliError, match="stopping"):
            call("s", "u")
        assert len(claude_stub.records()) == 1

    def test_no_more_than_two_at_a_time(self, claude_stub):
        claude_stub.set(claude_stub.answer("ok", sleep=0.6))
        call = build()
        threads = [threading.Thread(target=call, args=("s", "u")) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        marks = sorted([(r["at"], 1) for r in claude_stub.records("start")]
                       + [(r["at"], -1) for r in claude_stub.records("end")])
        running = most = 0
        for _, step in marks:
            running += step
            most = max(most, running)
        assert len(claude_stub.records()) == 5
        assert most == cli_caller.MAX_CONCURRENT == 2

    def test_old_leftovers_are_removed_and_fresh_ones_kept(self, claude_stub):
        old, fresh, other = (claude_stub.scratch / name for name in
                             ("millhand-cli-old", "millhand-cli-fresh", "someone-elses"))
        for path in (old, fresh, other):
            path.mkdir()
        long_ago = time.time() - 7200
        os.utime(old, (long_ago, long_ago))
        os.utime(other, (long_ago, long_ago))
        build()
        assert sorted(p.name for p in claude_stub.scratch.iterdir()) == [
            "millhand-cli-fresh", "someone-elses"]


class TestWhatCameBack:
    def test_a_cut_off_answer_is_the_jobs_failure(self, claude_stub):
        claude_stub.set(claude_stub.answer("half an answ", stop="max_tokens"),
                        claude_stub.failure("API Error", stop="refusal"),
                        claude_stub.failure("API Error: Claude's response exceeded the 32000 "
                                            "output token maximum.", turns=4,
                                            error="max_output_tokens"),
                        # The CLI carried on past its cap and reports success:
                        # this is only the end of the answer.
                        claude_stub.answer("…and so I look forward to hearing from you.", turns=2),
                        claude_stub.answer("", stop="end_turn"),
                        claude_stub.answer("text", stop="something_new"))
        call = build()
        for _ in range(4):
            with pytest.raises(IncompleteResponse, match="empty content"):
                call("s", "u")
        for _ in range(2):   # empty, or a reason we do not know: failed, not counted
            with pytest.raises(cli_caller.CliError, match="empty content") as raised:
                call("s", "u")
            assert not isinstance(raised.value, IncompleteResponse)

    @pytest.mark.parametrize("status,transient", [(404, False), (401, False),
                                                  (500, True), (529, True)])
    def test_an_api_error_keeps_its_status(self, claude_stub, status, transient):
        claude_stub.set(claude_stub.failure("There's an issue with the selected model.",
                                            status=status))
        with pytest.raises(cli_caller.CliError) as raised:
            build()("s", "u")
        assert raised.value.status_code == status
        assert _is_transient_provider_error(raised.value) is transient

    def test_a_throttle_that_is_not_the_plan_is_retried(self, claude_stub):
        claude_stub.set(claude_stub.failure(
            "API Error: Server is temporarily limiting requests (not your usage limit)",
            status=429))
        with pytest.raises(cli_caller.CliError) as raised:
            build()("s", "u")
        assert _is_rate_limit_error(raised.value) and _is_transient_provider_error(raised.value)

    @pytest.mark.parametrize("text,status", [
        ("You've hit your session limit · resets 3:45pm", None),
        ("You’ve hit your weekly limit · resets Mon 12:00am", 429),
        ("You've hit your Opus limit · resets 3:45pm", None),
        ("You've hit your 5-hour limit · resets 3:45pm", None),
        ("You're out of usage credits", None),
        ("API Error: Request rejected (429)", 429),
    ])
    def test_a_plan_limit_stops_the_caller(self, claude_stub, text, status, capsys):
        claude_stub.set(claude_stub.failure(text, status=status), claude_stub.answer("ok"))
        call = build()
        for _ in range(2):
            with pytest.raises(PlanLimitReached, match="plan limit") as raised:
                call("s", "u")
            assert not _is_transient_provider_error(raised.value)
        assert len(claude_stub.records()) == 1, "a second process was started"
        assert capsys.readouterr().out.count("[claude-code]") == 1

    def test_a_rejected_window_is_a_plan_limit_whatever_it_says(self, claude_stub):
        claude_stub.set(claude_stub.failure("Something new about your plan",
                                            limit={"status": "rejected"}))
        with pytest.raises(PlanLimitReached, match="Something new"):
            build()("s", "u")

    def test_a_plan_limit_is_held_for_the_model_that_hit_it(self, claude_stub):
        claude_stub.set(claude_stub.failure("You've hit your Opus limit", status=429),
                        claude_stub.answer("ok"))
        with pytest.raises(PlanLimitReached):
            build()("s", "u")
        assert cli_caller.build(CLAUDE, "claude-sonnet-5-6")("s", "u") == "ok"
        with pytest.raises(PlanLimitReached, match="Opus limit"):
            build()("s", "u")
        assert len(claude_stub.records()) == 2

    def test_a_billed_answer_stops_every_model(self, claude_stub):
        claude_stub.set(claude_stub.answer("paid for", limit={"isUsingOverage": True}),
                        claude_stub.answer("ok"))
        build()("s", "u")
        with pytest.raises(PlanLimitReached, match="usage credits"):
            cli_caller.build(CLAUDE, "claude-sonnet-5-6")("s", "u")
        assert len(claude_stub.records()) == 1

    def test_an_answer_with_no_stop_reason_is_kept(self, claude_stub):
        claude_stub.set(claude_stub.answer("whole", stop=None))
        assert build()("s", "u") == "whole"

    def test_waiting_for_a_slot_is_not_the_providers_time(self, claude_stub):
        from pipeline import gemini_limits
        call = build()
        credited = []

        def go():
            gemini_limits.take_pacer_wait()
            call("s", "u")
            credited.append(gemini_limits.take_pacer_wait())

        thread = threading.Thread(target=go)
        with cli_caller._slots, cli_caller._slots:
            thread.start()
            time.sleep(0.5)
        thread.join(30)
        assert credited and credited[0] >= 0.3

    def test_a_plan_limit_says_when_it_resets(self, claude_stub):
        claude_stub.set(claude_stub.failure("Usage limit reached", status=429,
                                            limit={"status": "rejected"}))
        with pytest.raises(PlanLimitReached, match=r"\(resets \w{3} \d\d:\d\d\)"):
            build()("s", "u")

    @pytest.mark.parametrize("events,why", [
        ({"limit": {"isUsingOverage": True}}, "usage credits"),
        ({"key_source": "ANTHROPIC_API_KEY"}, "API key"),
    ])
    def test_a_billed_answer_is_kept_and_nothing_more_is_sent(self, claude_stub, events, why,
                                                              capsys):
        claude_stub.set(claude_stub.answer("paid for", **events), claude_stub.answer("ok"))
        call = build()
        assert call("s", "u") == "paid for"
        assert why in capsys.readouterr().out
        with pytest.raises(PlanLimitReached, match=why):
            call("s", "u")
        assert len(claude_stub.records()) == 1

    def test_the_next_caller_is_refused_too(self, claude_stub):
        # The UI builds a caller for each task and an apply kit two.
        claude_stub.set(claude_stub.answer("paid for", limit={"isUsingOverage": True}))
        first, second = build(), build()
        first("s", "u")
        for call in (second, build()):
            with pytest.raises(PlanLimitReached, match="usage credits"):
                call("s", "u")
        assert len(claude_stub.records()) == 1

    @pytest.mark.parametrize("reply, lasts", [
        (("failure", {"status": "rejected", "resetsAt": "soon"}), "until it resets"),
        (("failure", {"status": "rejected", "resetsAt": None}), "an hour"),
        (("answer", {"isUsingOverage": True, "resetsAt": "soon"}), "until it resets"),
        (("answer", {"isUsingOverage": True, "resetsAt": None}), "for good"),
    ])
    def test_how_long_nothing_more_is_sent(self, claude_stub, reply, lasts):
        kind, limit = reply
        soon = int(time.time()) + 900
        limit = {**limit, "resetsAt": soon if limit["resetsAt"] == "soon" else None}
        if kind == "failure":
            claude_stub.set(claude_stub.failure("Usage limit reached", status=429, limit=limit))
            with pytest.raises(PlanLimitReached):
                build()("s", "u")
        else:
            claude_stub.set(claude_stub.answer("paid for", limit=limit))
            build()("s", "u")
        [(_, until)] = cli_caller._refused.values()
        if lasts == "until it resets":
            assert until == soon
        elif lasts == "an hour":
            assert time.time() + 3500 < until <= time.time() + 3600
        else:
            assert until == math.inf

    def test_a_refusal_that_has_run_out_lets_calls_through(self, claude_stub):
        cli_caller._refused["claude-code", None] = ("Claude Code plan limit", time.time() - 1)
        claude_stub.set(claude_stub.answer("ok"))
        assert build()("s", "u") == "ok"

    def test_no_result_reports_the_error_without_addresses(self, claude_stub):
        claude_stub.set({"exit": 3, "stderr": "boom for someone@example.com\n" + "x" * 900})
        with pytest.raises(cli_caller.CliError, match="exited with 3") as raised:
            build()("s", "u")
        assert "someone@" not in str(raised.value) and len(str(raised.value)) < 300

    def test_an_answer_using_the_account_address_is_thrown_away(self, claude_stub):
        claude_stub.set(claude_stub.answer(f"Contact me at {STUB_ACCOUNT_EMAIL.upper()}."))
        with pytest.raises(IncompleteResponse, match="account's email") as raised:
            build()("A résumé with no address.", "u")
        assert "@" not in str(raised.value)
        assert not _is_transient_provider_error(raised.value)

    def test_the_address_is_fine_when_the_documents_hold_it(self, claude_stub):
        claude_stub.set(claude_stub.answer(f"Contact me at {STUB_ACCOUNT_EMAIL}."))
        assert STUB_ACCOUNT_EMAIL in build()(f"Email: {STUB_ACCOUNT_EMAIL}", "u")


class TestNothingButThePlanCanBeBilled:
    BILLING = {
        "ANTHROPIC_API_KEY": "sk-ant-x", "ANTHROPIC_AUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "http://x",
        "ANTHROPIC_MODEL": "m", "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": "1",
        "CLAUDE_CODE_OAUTH_TOKEN": "t", "CLAUDECODE": "1", "CLAUDE_CODE_MAX_RETRIES": "10",
        "GEMINI_API_KEY": "g", "OPENAI_API_KEY": "o", "GH_TOKEN": "gh",
    }

    def test_the_child_gets_none_of_it_and_the_parent_keeps_it(self, claude_stub, monkeypatch):
        for name, value in self.BILLING.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/somewhere")
        before = dict(os.environ)
        build()("s", "u")
        assert dict(os.environ) == before
        switches = dict(CLAUDE.headless.switches)
        for record in claude_stub.records("auth") + claude_stub.records():
            env = record["env"]
            left = set(self.BILLING) & set(env) - set(switches)
            assert not left
            assert env["CLAUDE_CONFIG_DIR"] == "/somewhere"
            assert {name: env[name] for name in switches} == switches

    def test_the_switches_that_keep_this_machine_out_of_the_prompt(self):
        switches = dict(CLAUDE.headless.switches)
        for name in ("ATTACHMENTS", "CLAUDE_MDS", "AUTO_MEMORY", "ENVIRONMENT_INFO",
                     "CURRENT_DATE", "REFUSAL_FALLBACK"):
            assert switches[f"CLAUDE_CODE_DISABLE_{name}"] == "1"
        assert switches["CLAUDE_CODE_MAX_RETRIES"] == "0"

    def test_the_sign_in_is_checked_once_in_the_same_environment(self, claude_stub):
        call = build()
        call("s", "u")
        call("s", "u")
        (auth,) = claude_stub.records("auth")
        assert auth["argv"] == ["--setting-sources", "", "auth", "status"]

    @pytest.mark.parametrize("auth,says", [
        ({"loggedIn": True, "authMethod": "api_key"}, "would bill api_key"),
        ({"loggedIn": True, "authMethod": "oauth_token"}, "would bill oauth_token"),
        ({"loggedIn": True, "authMethod": "third_party"}, "would bill third_party"),
        ({"loggedIn": True, "authMethod": "me@example.com"}, "would bill another sign-in"),
        ({"loggedIn": False, "authMethod": "none"}, "not signed in"),
        ("not json", "Could not read"),
        ("[]", "Could not read"),
    ])
    def test_any_other_sign_in_is_refused_before_anything_is_sent(self, claude_stub, auth, says):
        if isinstance(auth, dict):
            auth = {"email": STUB_ACCOUNT_EMAIL, "orgName": "Example Org", **auth}
        claude_stub.set(auth=auth)
        with pytest.raises(cli_caller.CliNotReady, match=says) as raised:
            build()
        assert STUB_ACCOUNT_EMAIL not in str(raised.value)
        assert "Example Org" not in str(raised.value)
        assert claude_stub.records() == []

    def test_a_missing_cli_says_how_to_get_it(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PATH", str(tmp_path))
        with pytest.raises(cli_caller.CliNotReady, match="not installed") as raised:
            build()
        assert CLAUDE.install_hint in str(raised.value)


def _gone(pid: int, wait: float = 10.0) -> bool:
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if not pid_alive(pid):
            return True
        # Killed but not yet reaped by whatever adopted it.
        status = Path(f"/proc/{pid}/status")
        if status.exists() and "State:\tZ" in status.read_text(errors="replace"):
            return True
        time.sleep(0.05)
    return False
