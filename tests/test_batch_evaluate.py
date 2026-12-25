"""Tests for pipeline/batch_evaluate.py"""

import csv
import json
import os
import re
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from pipeline import batch_evaluate as eval_mod
from pipeline._batch_common import IncompleteResponse, PlanLimitReached
from pipeline.daily_digest import abandoned_count, run_failure
from pipeline import gemini_limits as gl
from tests.conftest import evaluate_without_a_provider, fake_clock, real_pacers_on_fake_clock
from pipeline.batch_evaluate import (
    _build_caller,
    _call_with_retry,
    _check_provider,
    _detect_provider,
    _is_rate_limit_error,
    _is_transient_provider_error,
    _PROVIDER_KEYS,
    EvalRun,
    PROVIDER_BASE_URLS,
    PROVIDER_DEFAULTS,
    PROVIDER_SDK_MODULE,
    provider_sdk_missing,
    resolve_caller,
    run,
)


class TestDeepSeekProvider:
    """DeepSeek's direct API (OpenAI-compatible, cheaper than DeepInfra hosting the
    same weights) as a first-class provider for cheap mass evaluation."""

    def test_registered_in_every_provider_table(self):
        assert "deepseek" in PROVIDER_DEFAULTS
        assert _PROVIDER_KEYS["deepseek"] == "DEEPSEEK_API_KEY"
        assert "api.deepseek.com" in PROVIDER_BASE_URLS["deepseek"]
        from pipeline.app import onboard
        assert onboard.PROVIDER_SECRETS["deepseek"] == "DEEPSEEK_API_KEY"

    def test_detect_provider_finds_deepseek_by_key(self, monkeypatch):
        monkeypatch.delenv("BATCH_PROVIDER", raising=False)
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds")
        assert _detect_provider() == "deepseek"

    def test_build_caller_targets_the_direct_api(self, monkeypatch):
        cap = {}
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-key")
        monkeypatch.setattr("pipeline.batch_evaluate._build_openai_compat_caller",
                            lambda model, api_key, base_url=None, **kw:
                                cap.update(model=model, api_key=api_key, base_url=base_url))
        _build_caller("deepseek", "deepseek-chat")
        assert cap["api_key"] == "sk-ds-key"
        assert "api.deepseek.com" in cap["base_url"]
        assert cap["model"] == "deepseek-chat"


class TestResolveCaller:
    """One shared caller-builder used by cover letters, tailoring, and the
    article digest — provider/model precedence in a single place."""

    def test_unknown_provider_raises_clear_error_not_keyerror(self, monkeypatch):
        # Unknown provider with no model override must raise a helpful RuntimeError,
        # never a bare KeyError from PROVIDER_DEFAULTS[provider].
        for v in ("BATCH_MODEL", "COVER_MODEL"):
            monkeypatch.delenv(v, raising=False)
        with pytest.raises(RuntimeError):
            resolve_caller("nonsense-provider")

    def test_no_provider_configured_raises(self, monkeypatch):
        # Derive from the provider table — a hand-copied list here missed
        # DEEPSEEK_API_KEY when that provider landed (review finding), making
        # the test's outcome depend on the developer's .env.
        from pipeline.batch_evaluate import _PROVIDER_KEYS
        for v in ("BATCH_PROVIDER", *_PROVIDER_KEYS.values()):
            monkeypatch.delenv(v, raising=False)
        with pytest.raises(RuntimeError):
            resolve_caller()

    def test_lead_env_takes_precedence(self, monkeypatch):
        # COVER_MODEL (lead_env) should win over BATCH_MODEL.
        captured = {}
        monkeypatch.setenv("COVER_MODEL", "cover-model")
        monkeypatch.setenv("BATCH_MODEL", "batch-model")
        monkeypatch.setattr("pipeline.batch_evaluate._build_caller",
                            lambda provider, model, **kw: captured.update(provider=provider, model=model))
        resolve_caller("deepinfra", lead_env="COVER_MODEL")
        assert captured["model"] == "cover-model"

    def _capture_build(self, monkeypatch):
        captured = {}
        monkeypatch.setattr("pipeline.batch_evaluate._build_caller",
                            lambda provider, model, **kw: captured.update(provider=provider, model=model))
        return captured

    def test_lead_provider_env_selects_a_dedicated_provider(self, monkeypatch):
        # TAILOR_PROVIDER picks the provider for THIS caller, over BATCH_PROVIDER —
        # so you can evaluate on Gemini but tailor on Anthropic.
        for v in ("TAILOR_MODEL", "BATCH_MODEL"):
            monkeypatch.delenv(v, raising=False)
        monkeypatch.setenv("BATCH_PROVIDER", "gemini")
        monkeypatch.setenv("TAILOR_PROVIDER", "anthropic")
        cap = self._capture_build(monkeypatch)
        resolve_caller(lead_env="TAILOR_MODEL", lead_provider_env="TAILOR_PROVIDER")
        assert cap["provider"] == "anthropic"

    def test_dedicated_provider_does_not_fall_back_to_eval_model(self, monkeypatch):
        # The killer bug to avoid: TAILOR_PROVIDER=anthropic but no TAILOR_MODEL must
        # NOT inherit BATCH_MODEL (a Gemini id) — it uses the tailor provider's default.
        monkeypatch.delenv("TAILOR_MODEL", raising=False)
        monkeypatch.setenv("BATCH_MODEL", "gemini-3.1-flash-lite")
        monkeypatch.setenv("TAILOR_PROVIDER", "anthropic")
        cap = self._capture_build(monkeypatch)
        resolve_caller(lead_env="TAILOR_MODEL", lead_provider_env="TAILOR_PROVIDER")
        assert cap["model"] != "gemini-3.1-flash-lite"
        assert cap["model"] == PROVIDER_DEFAULTS["anthropic"]

    def test_dedicated_provider_wins_over_an_explicit_arg(self, monkeypatch):
        # Regression: the apply stage threads the EVAL provider in as provider=, so a
        # tailor override (TAILOR_PROVIDER) must beat that inherited arg — not lose to
        # it. (Triggered by an explicit --batch-provider.)
        monkeypatch.setenv("TAILOR_PROVIDER", "anthropic")
        monkeypatch.setenv("TAILOR_MODEL", "claude-x")
        cap = self._capture_build(monkeypatch)
        resolve_caller("gemini", lead_env="TAILOR_MODEL", lead_provider_env="TAILOR_PROVIDER")
        assert cap["provider"] == "anthropic"   # TAILOR_PROVIDER, not the passed "gemini"

    def test_dedicated_provider_uses_its_own_lead_model(self, monkeypatch):
        monkeypatch.setenv("TAILOR_PROVIDER", "anthropic")
        monkeypatch.setenv("TAILOR_MODEL", "claude-custom-x")
        cap = self._capture_build(monkeypatch)
        resolve_caller(lead_env="TAILOR_MODEL", lead_provider_env="TAILOR_PROVIDER")
        assert cap["provider"] == "anthropic" and cap["model"] == "claude-custom-x"

    def test_no_lead_provider_keeps_the_eval_chain(self, monkeypatch):
        # Guard: with TAILOR_PROVIDER unset, behavior is unchanged — eval provider +
        # the BATCH_MODEL fallback.
        monkeypatch.delenv("TAILOR_PROVIDER", raising=False)
        monkeypatch.delenv("TAILOR_MODEL", raising=False)
        monkeypatch.setenv("BATCH_PROVIDER", "gemini")
        monkeypatch.setenv("BATCH_MODEL", "gemini-eval-x")
        cap = self._capture_build(monkeypatch)
        resolve_caller(lead_env="TAILOR_MODEL", lead_provider_env="TAILOR_PROVIDER")
        assert cap["provider"] == "gemini" and cap["model"] == "gemini-eval-x"


class TestDetectProvider:
    def test_returns_none_when_no_keys(self, monkeypatch):
        for key in ("BATCH_PROVIDER", "GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        assert _detect_provider() is None

    def test_explicit_batch_provider_wins(self, monkeypatch):
        monkeypatch.setenv("BATCH_PROVIDER", "openai")
        monkeypatch.setenv("GEMINI_API_KEY", "gkey")
        assert _detect_provider() == "openai"

    def test_gemini_detected_first(self, monkeypatch):
        for key in ("BATCH_PROVIDER", "GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("GEMINI_API_KEY", "gkey")
        monkeypatch.setenv("OPENAI_API_KEY", "okey")
        assert _detect_provider() == "gemini"

    def test_groq_before_openai(self, monkeypatch):
        for key in ("BATCH_PROVIDER", "GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("GROQ_API_KEY", "gkey")
        monkeypatch.setenv("OPENAI_API_KEY", "okey")
        assert _detect_provider() == "groq"

    def test_anthropic_last(self, monkeypatch):
        for key in ("BATCH_PROVIDER", "GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "akey")
        assert _detect_provider() == "anthropic"

    def test_explicit_batch_provider_case_insensitive(self, monkeypatch):
        monkeypatch.setenv("BATCH_PROVIDER", "  Anthropic  ")
        assert _detect_provider() == "anthropic"


class TestCheckProvider:
    def test_ollama_no_key_required(self, monkeypatch):
        monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
        assert _check_provider("ollama") is None

    def test_returns_error_when_gemini_key_missing(self, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        err = _check_provider("gemini")
        assert err is not None
        assert "GEMINI_API_KEY" in err

    def test_returns_none_when_key_present(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "testkey")
        assert _check_provider("anthropic") is None

    def test_returns_error_when_groq_key_missing(self, monkeypatch):
        monkeypatch.delenv("GROQ_API_KEY", raising=False)
        err = _check_provider("groq")
        assert err is not None
        assert "GROQ_API_KEY" in err


class TestProviderSdkModule:
    """A key with no SDK behind it is not a working API path: the builders
    import their SDK lazily, so before this the UI offered the path and the
    first evaluation died on an ImportError."""

    def test_names_every_provider(self):
        # A provider added to PROVIDER_DEFAULTS without an entry here would
        # read as ready (unknown → None) with nothing checked.
        assert set(PROVIDER_SDK_MODULE) == set(PROVIDER_DEFAULTS)

    def test_only_an_agent_cli_imports_nothing(self):
        assert ({p for p, module in PROVIDER_SDK_MODULE.items() if module is None}
                == set(eval_mod.HEADLESS_PROVIDERS))

    @pytest.mark.parametrize("provider", sorted(p for p, m in PROVIDER_SDK_MODULE.items() if m))
    def test_names_the_module_the_builder_imports(self, provider, monkeypatch):
        """Blocking the named module stops that provider's caller being built,
        so the table names what `_build_single_caller` actually imports rather
        than a guess at it. Every key is set, so only the import can fail."""
        import builtins
        blocked = PROVIDER_SDK_MODULE[provider]
        real_import = builtins.__import__

        def guarded(name, globals=None, locals=None, fromlist=(), level=0):
            wanted = {name, *(f"{name}.{f}" for f in fromlist or ())}
            if any(w == blocked or w.startswith(blocked + ".") for w in wanted):
                raise ImportError(f"blocked {blocked}")
            return real_import(name, globals, locals, fromlist, level)

        for key in _PROVIDER_KEYS.values():
            monkeypatch.setenv(key, "k")
        monkeypatch.setattr(builtins, "__import__", guarded)
        with pytest.raises(ImportError, match=f"blocked {re.escape(blocked)}"):
            eval_mod._build_single_caller(provider, "some-model")

    def test_none_when_the_module_is_found(self, monkeypatch):
        monkeypatch.setattr(eval_mod.importlib.util, "find_spec", lambda name: object())
        assert provider_sdk_missing("anthropic") is None

    def test_the_module_when_find_spec_finds_nothing(self, monkeypatch):
        monkeypatch.setattr(eval_mod.importlib.util, "find_spec", lambda name: None)
        assert provider_sdk_missing("groq") == "openai"

    @pytest.mark.parametrize("exc", [ModuleNotFoundError("x"), ImportError("x"), ValueError("x")])
    def test_the_module_when_find_spec_raises(self, monkeypatch, exc):
        def find_spec(name):
            raise exc
        monkeypatch.setattr(eval_mod.importlib.util, "find_spec", find_spec)
        assert provider_sdk_missing("gemini") == "google.genai"

    def test_a_dotted_name_whose_parent_is_missing(self, monkeypatch):
        # The real find_spec raises here instead of returning None.
        monkeypatch.setitem(PROVIDER_SDK_MODULE, "gemini", "no_such_pkg_for_millhand.genai")
        assert provider_sdk_missing("gemini") == "no_such_pkg_for_millhand.genai"

    def test_an_unknown_provider_is_left_to_build_caller(self, monkeypatch):
        def find_spec(name):
            raise AssertionError("nothing to look up for an unknown provider")
        monkeypatch.setattr(eval_mod.importlib.util, "find_spec", find_spec)
        assert provider_sdk_missing("nope") is None


class TestRunDryRun:
    def _make_career_ops(self, tmp_path: Path) -> Path:
        career_ops = tmp_path / "career-ops"
        batch_dir = career_ops / "batch"
        batch_dir.mkdir(parents=True)
        tsv = batch_dir / "batch-input.tsv"
        with open(tsv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["id", "url", "source", "notes"], delimiter="\t")
            writer.writeheader()
            writer.writerows([
                {"id": "1", "url": "https://a.com", "source": "Acme", "notes": "Eng"},
                {"id": "2", "url": "https://b.com", "source": "Globex", "notes": "Dev"},
            ])
        cv_path = career_ops / "cv.md"
        cv_path.write_text("# My CV\nSoftware Engineer with experience.", encoding="utf-8")
        return career_ops

    def test_no_provider_configured_returns_zero(self, tmp_path, monkeypatch):
        career_ops = self._make_career_ops(tmp_path)
        for key in ("BATCH_PROVIDER", "GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        result = run(career_ops, dry_run=True)
        assert result == EvalRun(0)

    def test_no_tsv_returns_zero(self, tmp_path, monkeypatch):
        career_ops = tmp_path / "career-ops"
        career_ops.mkdir()
        monkeypatch.setenv("BATCH_PROVIDER", "anthropic")
        result = run(career_ops, dry_run=True)
        assert result == EvalRun(0)

    def test_dry_run_returns_pending_count(self, tmp_path, monkeypatch):
        career_ops = self._make_career_ops(tmp_path)
        monkeypatch.setenv("BATCH_PROVIDER", "anthropic")
        result = run(career_ops, provider="anthropic", dry_run=True)
        assert result == EvalRun(2)

    def test_dry_run_skips_completed(self, tmp_path, monkeypatch):
        career_ops = self._make_career_ops(tmp_path)
        state_path = career_ops / "batch" / "batch-api-state.json"
        state_path.write_text(json.dumps({"jobs": {"1": {"status": "completed"}}}), encoding="utf-8")
        monkeypatch.setenv("BATCH_PROVIDER", "anthropic")
        result = run(career_ops, provider="anthropic", dry_run=True)
        assert result == EvalRun(1)

    def test_unknown_provider_returns_zero(self, tmp_path, monkeypatch):
        career_ops = self._make_career_ops(tmp_path)
        result = run(career_ops, provider="unknownprovider", dry_run=True)
        assert result == EvalRun(0)


class TestModelResolution:
    """Test the BATCH_MODEL fallback chain. The empty-string case is the
    one that bit us in CI: `BATCH_MODEL: ${{ vars.BATCH_MODEL || '' }}`
    in the workflow YAML injects "" when the repo variable isn't set."""

    def _resolve(self, monkeypatch, model_arg=None, env_value=None, provider="gemini"):
        """Reproduce the exact resolution logic from batch_evaluate.run() so
        the test pins the contract without needing a full pipeline run."""
        from pipeline.batch_evaluate import PROVIDER_DEFAULTS
        if env_value is None:
            monkeypatch.delenv("BATCH_MODEL", raising=False)
        else:
            monkeypatch.setenv("BATCH_MODEL", env_value)
        model = model_arg or os.environ.get("BATCH_MODEL") or PROVIDER_DEFAULTS[provider]
        return model

    def test_explicit_arg_wins(self, monkeypatch):
        monkeypatch.setenv("BATCH_MODEL", "from-env")
        assert self._resolve(monkeypatch, model_arg="explicit") == "explicit"

    def test_env_value_used_when_arg_missing(self, monkeypatch):
        assert self._resolve(monkeypatch, env_value="my-model") == "my-model"

    def test_unset_env_falls_back_to_provider_default(self, monkeypatch):
        assert self._resolve(monkeypatch, env_value=None, provider="gemini") == "gemini-2.5-flash"

    def test_empty_string_env_falls_back_to_provider_default(self, monkeypatch):
        # Regression test: GHA workflow `${{ vars.X || '' }}` pattern injects ""
        # when X isn't set. Before the fix, this empty string overrode the
        # provider default and got sent to the API as the model name, causing
        # "GenerateContentRequest.model: unexpected model name format".
        assert self._resolve(monkeypatch, env_value="", provider="gemini") == "gemini-2.5-flash"

    def test_empty_string_env_falls_back_for_anthropic(self, monkeypatch):
        assert self._resolve(monkeypatch, env_value="", provider="anthropic") == "claude-haiku-5-5"

    def test_whitespace_only_env_is_NOT_treated_as_empty(self, monkeypatch):
        # `"   " or default` evaluates to "   " (truthy). This is intentional
        # — whitespace might be a typo we want the API to reject loudly rather
        # than silently using the default. The fix is only for the literal
        # empty-string case GHA actually produces.
        result = self._resolve(monkeypatch, env_value="   ", provider="gemini")
        assert result == "   "


class TestIsRateLimitError:
    """Test the cross-provider rate-limit detector. Uses string matching as
    a fallback so we don't have to import every SDK's exception classes."""

    def test_detects_anthropic_style_message(self):
        class FakeErr(Exception):
            pass
        assert _is_rate_limit_error(FakeErr("Error code: 429 - rate_limit_error"))

    def test_detects_gemini_style_resource_exhausted(self):
        # google-genai raises errors with ResourceExhausted / 429 / quota
        # phrasing depending on version.
        assert _is_rate_limit_error(Exception("ResourceExhausted: Quota exceeded"))

    def test_detects_openai_style_rate_limit(self):
        assert _is_rate_limit_error(Exception("Rate limit reached for requests"))

    def test_detects_too_many_requests(self):
        assert _is_rate_limit_error(Exception("HTTP 429: Too Many Requests"))

    def test_detects_via_status_code_attribute(self):
        # SDKs sometimes attach status_code without putting it in the message.
        class HttpErr(Exception):
            status_code = 429
        assert _is_rate_limit_error(HttpErr("something went wrong"))

    def test_detects_via_code_attribute(self):
        class HttpErr(Exception):
            code = 429
        assert _is_rate_limit_error(HttpErr("ugh"))

    def test_does_not_match_unrelated_errors(self):
        # Critical: non-rate-limit errors must NOT trigger retry, otherwise
        # we'd silently retry real failures and waste API quota.
        assert not _is_rate_limit_error(Exception("Invalid API key"))
        assert not _is_rate_limit_error(Exception("model not found"))
        assert not _is_rate_limit_error(Exception("connection refused"))
        assert not _is_rate_limit_error(ValueError("bad input"))


class TestTransientProviderErrors:
    """5xx / 'inference error' / timeouts must trigger retry AND model
    failover — a live run lost 183/200 jobs to a deepinfra endpoint returning
    HTTP 500 'inference error' while a 3-model failover chain sat unused
    (only rate-limits swapped)."""

    def test_500_status_attribute(self):
        class HttpErr(Exception):
            status_code = 500
        assert _is_transient_provider_error(HttpErr("boom"))

    def test_deepinfra_inference_error_message(self):
        assert _is_transient_provider_error(
            Exception("Error code: 500 - {'error': {'message': 'inference error', "
                      "'type': 'api_error', 'param': None, 'code': None}}"))

    def test_timeout_and_rate_limit_also_transient(self):
        assert _is_transient_provider_error(Exception("Request timed out."))
        assert _is_transient_provider_error(Exception("429 Too Many Requests"))

    def test_caller_errors_still_raise(self):
        # Auth/bad-model must NOT burn the failover chain or retry budget.
        assert not _is_transient_provider_error(Exception("Invalid API key"))
        assert not _is_transient_provider_error(Exception("model not found"))
        class NotFound(Exception):
            status_code = 404
        assert not _is_transient_provider_error(NotFound("no such model"))

    def test_empty_content_is_transient(self):
        # A 200-with-empty-body (degraded endpoint, or a reasoning model that
        # burned its budget thinking) must fail over, not kill the job — a live
        # rerun lost jobs to "provider returned empty content" with two healthy
        # fallback models configured.
        assert _is_transient_provider_error(RuntimeError("provider returned empty content"))
        assert _is_transient_provider_error(RuntimeError("anthropic returned empty content"))

    def test_failover_swaps_on_empty_content(self, monkeypatch):
        from pipeline.batch_evaluate import _build_failover_caller
        def empty(system, user):
            raise RuntimeError("provider returned empty content")
        def alive(system, user):
            return "from-backup"
        monkeypatch.setattr(
            "pipeline.batch_evaluate._build_single_caller",
            lambda provider, model, disable_thinking=False:
                empty if model == "primary" else alive)
        call = _build_failover_caller("deepinfra", ["primary", "backup"])
        assert call("s", "u") == "from-backup"

    def test_a_cut_off_lead_is_still_counted_behind_an_overloaded_sibling(self, monkeypatch):
        """The last member's error decides retry and backoff; a cut-off earlier
        in the chain rides as its cause, so the job is still charged (#206)."""
        from pipeline.batch_evaluate import _build_failover_caller
        cut = IncompleteResponse("anthropic returned empty content (stop_reason=max_tokens)")
        busy = RuntimeError("Error code: 429 - rate limit exceeded")
        def raise_(e):
            def f(system, user):
                raise e
            return f
        monkeypatch.setattr(
            "pipeline.batch_evaluate._build_single_caller",
            lambda provider, model, disable_thinking=False:
                raise_(cut) if model == "primary" else raise_(busy))
        with pytest.raises(RuntimeError, match="429") as exc:
            _build_failover_caller("anthropic", ["primary", "backup"])("s", "u")
        assert exc.value.__cause__ is cut
        assert eval_mod._is_countable_failure(exc.value)
        assert eval_mod._is_rate_limit_error(exc.value)   # backoff unchanged

    def test_failover_swaps_on_500(self, monkeypatch):
        from pipeline.batch_evaluate import _build_failover_caller
        def dead(system, user):
            raise Exception("Error code: 500 - inference error")
        def alive(system, user):
            return "from-backup"
        monkeypatch.setattr(
            "pipeline.batch_evaluate._build_single_caller",
            lambda provider, model, disable_thinking=False:
                dead if model == "primary" else alive)
        call = _build_failover_caller("deepinfra", ["primary", "backup"])
        assert call("s", "u") == "from-backup"

    def test_retry_backs_off_on_500_then_succeeds(self):
        calls = []
        def flaky(system, user):
            calls.append(1)
            if len(calls) == 1:
                raise Exception("Error code: 500 - inference error")
            return "recovered"
        assert _call_with_retry(flaky, "s", "u", sleep=lambda _: None) == "recovered"
        assert len(calls) == 2

    def test_dead_port_connection_error_is_not_transient(self):
        # openai's APIConnectionError prints a bare "Connection error." but the
        # real cause is on __cause__ — a dead OLLAMA_BASE_URL/port is a config
        # error that must fail loudly on job 1, not retry the full chain forever.
        exc = Exception("Connection error.")
        exc.__cause__ = OSError("All connection attempts failed")
        assert _is_transient_provider_error(exc) is False

    def test_connection_refused_is_not_transient(self):
        assert _is_transient_provider_error(Exception("Connection refused")) is False

    def test_server_disconnect_is_transient(self):
        # #2 regression: a mid-run server disconnect — openai's APIConnectionError
        # (str 'Connection error.', no status) whose __cause__ is a transient
        # protocol error — must retry/fail over, NOT fail the job on attempt 1.
        # Distinct from a dead port (cause 'All connection attempts failed'),
        # which stays non-transient (test_dead_port_connection_error_is_not_transient).
        exc = Exception("Connection error.")
        exc.__cause__ = Exception("Server disconnected without sending a response.")
        assert _is_transient_provider_error(exc) is True

    def test_bare_connection_error_is_transient(self):
        # A generic 'Connection error.' with no dead-host cause is a transient
        # blip, not a config error.
        assert _is_transient_provider_error(Exception("Connection error.")) is True

    def test_400_bad_request_is_not_transient(self):
        class BadReq(Exception):
            status_code = 400
        assert _is_transient_provider_error(BadReq("bad request")) is False

    def test_408_request_timeout_is_transient(self):
        class ReqTimeout(Exception):
            status_code = 408
        assert _is_transient_provider_error(ReqTimeout("slow")) is True

    def test_connection_reset_stays_transient(self):
        # A genuine mid-run network blip (reset/aborted) should still retry.
        assert _is_transient_provider_error(Exception("Connection reset by peer")) is True

    def test_empty_content_in_place_retries_are_capped(self):
        # Deterministic empty content (single model, no chain) must NOT re-run the
        # identical prompt 6x — cap it (still fails over inside a chain `caller`).
        from pipeline.batch_evaluate import _EMPTY_CONTENT_MAX_ATTEMPTS
        calls = []
        def empty(system, user):
            calls.append(1)
            raise RuntimeError("provider returned empty content")
        with pytest.raises(RuntimeError, match="empty content"):
            _call_with_retry(empty, "s", "u", max_attempts=6, sleep=lambda _: None)
        assert len(calls) == _EMPTY_CONTENT_MAX_ATTEMPTS    # not 6

    def test_budget_stops_retrying_before_timeout(self):
        # A provider-wide outage must not burn the full max_attempts x backoff —
        # the per-job wall-clock budget cuts it off. Fake monotonic jumps past
        # the budget after the first failure.
        clock = [0.0]
        def fake_monotonic():
            return clock[0]
        def always_500(system, user):
            clock[0] += 1000.0      # each call "takes" 1000s of wall-clock
            raise Exception("Error code: 500 - inference error")
        calls = []
        def counted(system, user):
            calls.append(1)
            return always_500(system, user)
        with pytest.raises(Exception, match="inference error"):
            _call_with_retry(counted, "s", "u", max_attempts=6, budget=600.0,
                             sleep=lambda _: None, monotonic=fake_monotonic)
        assert len(calls) == 1      # gave up after the budget was blown, not 6


class TestClientHardening:
    """Live incident: a hung endpoint + the SDK's 600s default timeout and 2
    hidden internal retries froze a 16-worker run for hours with zero output."""

    def test_openai_client_gets_timeout_and_no_sdk_retries(self, monkeypatch):
        import types
        captured = {}
        def fake_openai(**kw):
            captured.update(kw)
            return types.SimpleNamespace(chat=types.SimpleNamespace(
                completions=types.SimpleNamespace(create=lambda **k: None)))
        monkeypatch.setattr("openai.OpenAI", fake_openai)
        from pipeline.batch_evaluate import _build_openai_compat_caller
        _build_openai_compat_caller("m", "key", base_url="https://x/v1")
        assert captured["timeout"] == 180.0
        assert captured["max_retries"] == 0

    def test_llm_timeout_env(self, monkeypatch):
        from pipeline.batch_evaluate import _llm_timeout
        monkeypatch.setenv("LLM_TIMEOUT", "90")
        assert _llm_timeout() == 90.0
        monkeypatch.setenv("LLM_TIMEOUT", "garbage")
        assert _llm_timeout() == 180.0

    def test_anthropic_client_gets_timeout_and_no_sdk_retries(self, monkeypatch):
        # The anthropic SDK also defaults to 600s + 2 hidden retries; harden it
        # the same way as the openai-compat client.
        import types
        anthropic = pytest.importorskip("anthropic")
        captured = {}
        def fake(**kw):
            captured.update(kw)
            return types.SimpleNamespace(
                messages=types.SimpleNamespace(create=lambda **k: None))
        monkeypatch.setattr(anthropic, "Anthropic", fake)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
        from pipeline.batch_evaluate import _build_anthropic_caller
        _build_anthropic_caller("claude-x")
        assert captured["timeout"] == 180.0
        assert captured["max_retries"] == 0

    def test_gemini_client_gets_http_timeout(self, monkeypatch):
        import types
        genai = pytest.importorskip("google.genai")
        captured = {}
        def fake_client(**kw):
            captured.update(kw)
            return types.SimpleNamespace(
                models=types.SimpleNamespace(generate_content=lambda **k: None))
        monkeypatch.setattr(genai, "Client", fake_client)
        monkeypatch.setenv("GEMINI_API_KEY", "k")
        from pipeline.batch_evaluate import _build_gemini_caller
        _build_gemini_caller("gemini-x")
        # http_options.timeout is in milliseconds (180s → 180000ms).
        assert captured.get("http_options") is not None
        assert int(captured["http_options"].timeout) == 180000


_MISSING = object()


class TestCutOffCallers:
    """#204's caller half: the Gemini and OpenAI-compatible callers raise
    IncompleteResponse on a listed cut-off or withheld finish reason
    (`_GEMINI_CUT_FINISHES`, `_OPENAI_CUT_FINISHES`) and accept any other."""

    ANSWER = "<evaluation>whole</evaluation>"

    @staticmethod
    def _openai(monkeypatch, finish_reason, content=ANSWER):
        openai = pytest.importorskip("openai")

        def create(**kw):
            choice = SimpleNamespace(message=SimpleNamespace(content=content))
            if finish_reason is not _MISSING:
                choice.finish_reason = finish_reason
            return SimpleNamespace(choices=[choice])
        monkeypatch.setattr(openai, "OpenAI", lambda **kw: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
        return eval_mod._build_openai_compat_caller("m", "k")

    @staticmethod
    def _gemini(monkeypatch, finish_reason=_MISSING, block_reason=None, text=ANSWER):
        genai = pytest.importorskip("google.genai")
        candidates = [] if finish_reason is _MISSING else [SimpleNamespace(finish_reason=finish_reason)]
        resp = SimpleNamespace(text=text, candidates=candidates,
                               prompt_feedback=SimpleNamespace(block_reason=block_reason))
        monkeypatch.setattr(genai, "Client", lambda **kw: SimpleNamespace(
            models=SimpleNamespace(generate_content=lambda **k: resp)))
        monkeypatch.setenv("GEMINI_API_KEY", "k")
        return eval_mod._build_gemini_caller("gemini-x")

    @staticmethod
    def _assert_cut(call, reason):
        # The type is what counts it (#206); the wording is what the retry layer
        # reads to retry it once and fail over first.
        with pytest.raises(IncompleteResponse, match=f"empty content.*{re.escape(reason)}") as exc:
            call("s", "u")
        assert eval_mod._is_transient_provider_error(exc.value)

    @pytest.mark.parametrize("finish", ["length", "content_filter", "LENGTH"])
    def test_openai_compat_raises_on_a_cut(self, monkeypatch, finish):
        self._assert_cut(self._openai(monkeypatch, finish), f"finish_reason={finish}")

    @pytest.mark.parametrize("finish", ["stop", None, _MISSING, "eos"],
                             ids=["stop", "none", "missing", "unknown"])
    def test_openai_compat_accepts_anything_else(self, monkeypatch, finish):
        assert self._openai(monkeypatch, finish)("s", "u") == self.ANSWER

    def test_gemini_raises_on_a_cut_given_as_an_enum(self, monkeypatch):
        types = pytest.importorskip("google.genai.types")
        call = self._gemini(monkeypatch, types.FinishReason.MAX_TOKENS)
        self._assert_cut(call, "finish_reason=MAX_TOKENS")

    @pytest.mark.parametrize("finish", ["SAFETY", "RECITATION", "PROHIBITED_CONTENT"])
    def test_gemini_raises_on_withheld_content(self, monkeypatch, finish):
        self._assert_cut(self._gemini(monkeypatch, finish), f"finish_reason={finish}")

    @pytest.mark.parametrize("enum", [False, True], ids=["string", "sdk-enum"])
    def test_gemini_raises_on_a_blocked_prompt(self, monkeypatch, enum):
        # No candidate at all: the prompt is what was refused.
        reason = pytest.importorskip("google.genai.types").BlockedReason.SAFETY if enum else "SAFETY"
        call = self._gemini(monkeypatch, block_reason=reason, text=None)
        self._assert_cut(call, "block_reason=SAFETY")

    @pytest.mark.parametrize("finish", ["STOP", "OTHER", None, _MISSING],
                             ids=["stop", "unlisted", "no-reason", "no-candidates"])
    def test_gemini_accepts_anything_else(self, monkeypatch, finish):
        call = self._gemini(monkeypatch, finish, block_reason="BLOCKED_REASON_UNSPECIFIED")
        assert call("s", "u") == self.ANSWER

    def test_gemini_accepts_the_sdk_enum_for_no_block(self, monkeypatch):
        types = pytest.importorskip("google.genai.types")
        call = self._gemini(monkeypatch, types.FinishReason.STOP,
                            block_reason=types.BlockedReason.BLOCKED_REASON_UNSPECIFIED)
        assert call("s", "u") == self.ANSWER


class TestAnthropicCaller:
    """The Claude call as current models answer it: thinking first, then text."""

    THINKING = SimpleNamespace(type="thinking")      # the SDK's ThinkingBlock has no .text

    @staticmethod
    def _text(t):
        return SimpleNamespace(type="text", text=t)

    def _caller(self, monkeypatch, content, stop_reason="end_turn", effort=None):
        anthropic = pytest.importorskip("anthropic")
        sent = {}

        def create(**kw):
            sent.update(kw)
            return SimpleNamespace(content=content, stop_reason=stop_reason)

        monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: SimpleNamespace(
            messages=SimpleNamespace(create=create)))
        monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
        if effort is not None:
            monkeypatch.setenv(eval_mod.ANTHROPIC_EFFORT_ENV, effort)
        return eval_mod._build_anthropic_caller("claude-x"), sent

    def test_joins_the_text_blocks_after_a_thinking_block(self, monkeypatch):
        call, _ = self._caller(monkeypatch, [self.THINKING, self._text("a"), self._text("b")])
        assert call("s", "u") == "ab"

    def test_request_shape(self, monkeypatch):
        call, sent = self._caller(monkeypatch, [self._text("ok")])
        call("PROFILE", "JD")
        # The profile is cached; the per-job JD is not.
        assert sent["system"] == [{"type": "text", "text": "PROFILE",
                                   "cache_control": {"type": "ephemeral"}}]
        assert sent["messages"] == [{"role": "user", "content": "JD"}]
        # Thinking counts toward max_tokens, so Claude gets more than the shared cap.
        assert sent["max_tokens"] == eval_mod.ANTHROPIC_MAX_TOKENS > eval_mod.MAX_TOKENS

    def test_effort_is_sent_when_set(self, monkeypatch):
        call, sent = self._caller(monkeypatch, [self._text("ok")], effort=" High ")
        call("s", "u")
        assert sent["extra_body"] == {"output_config": {"effort": "high"}}

    @pytest.mark.parametrize("effort", [None, ""])
    def test_no_effort_means_the_models_default(self, monkeypatch, effort):
        call, sent = self._caller(monkeypatch, [self._text("ok")], effort=effort)
        call("s", "u")
        assert "extra_body" not in sent

    @pytest.mark.parametrize("effort", ["extreme", "max"])
    def test_unusable_effort_warns_once_and_uses_the_default(self, monkeypatch, capsys, effort):
        # `max` is a real API value, but its thinking outruns the non-streamed cap.
        monkeypatch.setattr(eval_mod, "_warned_efforts", set())
        for _ in range(2):
            call, sent = self._caller(monkeypatch, [self._text("ok")], effort=effort)
            call("s", "u")
            assert "extra_body" not in sent
        assert capsys.readouterr().out.count(f"ANTHROPIC_EFFORT={effort!r}") == 1

    @pytest.mark.parametrize("content,stop_reason", [
        ([THINKING, SimpleNamespace(type="text", text="<report>half")], "max_tokens"),
        ([THINKING, SimpleNamespace(type="text", text="<report>half")], "refusal"),
        ([THINKING, SimpleNamespace(type="text", text="<report>half")], "a_future_reason"),
        ([THINKING], "end_turn"),
    ])
    def test_an_incomplete_answer_is_empty_content(self, monkeypatch, content, stop_reason):
        # Raised before write_job_result rejects it (#204), so it gets the
        # empty-content treatment first: failover, and at most one retry.
        call, _ = self._caller(monkeypatch, content, stop_reason=stop_reason)
        with pytest.raises(RuntimeError, match=f"empty content.*{stop_reason}") as exc:
            call("s", "u")
        assert eval_mod._is_empty_content_error(exc.value)
        assert eval_mod._is_transient_provider_error(exc.value)
        # Counted against the job (#206) only for a reason that says the JD is
        # what failed; an empty end_turn is the endpoint's fault, and a reason
        # the API adds later is not assumed to be the JD's.
        assert eval_mod._is_countable_failure(exc.value) is (stop_reason in ("max_tokens", "refusal"))


def _queued_career_ops(tmp_path, *, state_jobs=None, additions=None, rows=None):
    """A career-ops with a CV and queued jobs — 1 Acme and 2 Globex unless
    `rows` (batch-input.tsv lines) says otherwise."""
    rows = rows or ["1\thttps://a.com\tAcme\tEng", "2\thttps://b.com\tGlobex\tDev"]
    career_ops = tmp_path / "career-ops"
    batch = career_ops / "batch"
    (batch / "tracker-additions").mkdir(parents=True)
    with open(batch / "batch-input.tsv", "w", newline="", encoding="utf-8") as f:
        f.write("".join(f"{line}\n" for line in ["id\turl\tsource\tnotes", *rows]))
    (career_ops / "cv.md").write_text("# CV", encoding="utf-8")
    if state_jobs is not None:
        (batch / "batch-api-state.json").write_text(
            json.dumps({"jobs": state_jobs}), encoding="utf-8")
    for name in (additions or []):
        (batch / "tracker-additions" / name).write_text("1\t2026-06-01\tAcme\n", encoding="utf-8")
    return career_ops


def _state_path(career_ops):
    return career_ops / "batch" / "batch-api-state.json"


def _state_jobs(career_ops):
    return json.loads(_state_path(career_ops).read_text(encoding="utf-8"))["jobs"]


def _around_the_model(monkeypatch):
    """What run() does besides asking the model: no prompt build, no merge, and a
    zero job budget, so a transient failure gives up instead of backing off."""
    monkeypatch.setenv("LLM_JOB_BUDGET", "0")
    monkeypatch.setattr(eval_mod, "eval_system_prompt", lambda co: "SYSTEM")
    monkeypatch.setattr(eval_mod, "run_merge_tracker", lambda co: True)


def _harness(monkeypatch, career_ops, caller):
    """run() over `career_ops` with `caller` as the model, one worker."""
    _around_the_model(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(eval_mod, "_build_caller", lambda provider, model: caller)
    return SimpleNamespace(
        career_ops=career_ops, calls=[], failing={},
        seed=lambda jobs: _state_path(career_ops).write_text(
            json.dumps({"jobs": jobs}), encoding="utf-8"),
        jobs=lambda: _state_jobs(career_ops),
        run=lambda **kw: run(career_ops, provider="anthropic", concurrency=1, **kw))


class TestMergeAndConcurrency:
    """The interrupted-eval merge gap (#4) and the BATCH_CONCURRENCY=0 floor."""

    def test_merge_runs_when_unmerged_additions_and_zero_pending(self, tmp_path, monkeypatch):
        # Both jobs "completed" → 0 pending, but a TSV is still unmerged (an
        # interrupted prior run). The early return must heal it by merging.
        career_ops = _queued_career_ops(
            tmp_path,
            state_jobs={"1": {"status": "completed"}, "2": {"status": "completed"}},
            additions=["1.tsv"],
        )
        monkeypatch.setenv("BATCH_PROVIDER", "anthropic")
        called = []
        monkeypatch.setattr("pipeline.batch_evaluate.run_merge_tracker",
                            lambda co: called.append(co) or True)
        assert run(career_ops, provider="anthropic") == EvalRun(0)
        assert called == [career_ops]

    def test_no_merge_when_zero_pending_and_no_additions(self, tmp_path, monkeypatch):
        career_ops = _queued_career_ops(
            tmp_path,
            state_jobs={"1": {"status": "completed"}, "2": {"status": "completed"}},
            additions=[],
        )
        monkeypatch.setenv("BATCH_PROVIDER", "anthropic")
        called = []
        monkeypatch.setattr("pipeline.batch_evaluate.run_merge_tracker",
                            lambda co: called.append(co) or True)
        assert run(career_ops, provider="anthropic") == EvalRun(0)   # nothing to merge: clean
        assert called == []

    def test_an_unclean_heal_sweep_is_reported(self, tmp_path, monkeypatch):
        # The heal sweep's result is the run's: a kept refusal from an earlier
        # run is merged again here, refused again, and must not read as clean.
        career_ops = _queued_career_ops(
            tmp_path,
            state_jobs={"1": {"status": "completed"}, "2": {"status": "completed"}},
            additions=["1.tsv"],
        )
        monkeypatch.setattr("pipeline.batch_evaluate.run_merge_tracker", lambda co: False)
        assert run(career_ops, provider="anthropic") == EvalRun(0, merge_clean=False)

    @pytest.mark.parametrize("clean", [True, False])
    def test_the_post_evaluation_merge_is_reported(self, tmp_path, monkeypatch, clean):
        career_ops = _queued_career_ops(tmp_path)
        evaluate_without_a_provider(monkeypatch)
        called = []
        monkeypatch.setattr("pipeline.batch_evaluate.run_merge_tracker",
                            lambda co: called.append(co) or clean)
        assert run(career_ops, provider="anthropic") == EvalRun(2, merge_clean=clean)
        assert called == [career_ops]

    def test_concurrency_floored_to_one(self, tmp_path, monkeypatch, capsys):
        # BATCH_CONCURRENCY=0 would crash ThreadPoolExecutor(max_workers=0); the
        # floor keeps the eval stage from tracebacking after the expensive
        # earlier stages. Verified via the dry-run worker count.
        career_ops = _queued_career_ops(tmp_path)
        monkeypatch.setenv("BATCH_PROVIDER", "anthropic")
        run(career_ops, provider="anthropic", concurrency=0, dry_run=True)
        assert "workers=1" in capsys.readouterr().out


class TestFailureAllowance:
    """#206: a job whose evaluation fails the countable way — an answer cut off
    or refused, which repeats on the same JD — is re-queued on at most
    MAX_ATTEMPTS runs, then abandoned. Driven end to end through run() with a
    fake provider, one call per run, against one state file."""

    # Both tags the writer requires (#204).
    ANSWER = ("<evaluation><report># Report</report>"
              "<tracker_tsv>1\t2026-11-22\tGlobex\tDev\tEvaluated\t4.0/5\t\t"
              "[001](reports/001-globex-2026-11-22.md)\t</tracker_tsv>"
              '<summary>{"score": 4.0}</summary></evaluation>')

    CUT_OFF = IncompleteResponse("anthropic returned empty content (stop_reason=max_tokens)")

    @pytest.fixture
    def h(self, tmp_path, monkeypatch):
        def caller(system, user):
            company = "Acme" if "Acme" in user else "Globex"
            h.calls.append(company)
            if company in h.failing:
                raise h.failing[company]
            return h.answers.get(company, self.ANSWER)

        h = _harness(monkeypatch, _queued_career_ops(tmp_path), caller)
        h.answers = {}
        return h

    def test_a_runs_rows_carry_its_own_day_not_the_models(self, h, monkeypatch):
        """The day comes from `evaluation_day`, so a local evening run is not
        dated behind the cloud's rows, which merge-tracker would then keep."""
        monkeypatch.setattr(eval_mod, "evaluation_day", lambda: "2031-02-03")
        h.run()
        row = (h.career_ops / "batch" / "tracker-additions" / "2.tsv").read_text(encoding="utf-8")
        assert "\t2031-02-03\tGlobex\t" in row and "2026-11-22" not in row

    def test_a_countable_failure_is_abandoned_on_the_third_run(self, h, capsys):
        # Acme has failed before (a run that did not count). In this two-job
        # queue a FRESH failure is half the run and would be read as the run's
        # trouble on its first run; in a real queue of many it is a lone one.
        h.seed({"1": {"status": "failed", "error": "earlier"}})
        exc = h.failing["Acme"] = self.CUT_OFF
        for n in (1, 2):
            h.run()
            assert h.jobs()["1"]["status"] == "failed"
            assert h.jobs()["1"]["attempts"] == n
        assert h.jobs()["2"]["status"] == "completed"
        capsys.readouterr()

        h.run()                    # one job ran and failed: still counted
        job = h.jobs()["1"]
        assert (job["status"], job["attempts"]) == ("abandoned", eval_mod.MAX_ATTEMPTS) == ("abandoned", 3)
        assert job["error"] == str(exc)
        out = capsys.readouterr().out
        assert f"[1] ABANDONED after 3 failed runs: Acme — {exc}" in out
        assert "abandoned=1" in out
        assert abandoned_count(h.career_ops) == 1   # the digest reads what run() wrote

        assert h.run().processed == 0        # out of the queue for good
        assert h.calls.count("Acme") == 3

    def test_a_queue_of_only_stuck_jobs_is_counted(self, h):
        """Every job fails, and nothing succeeds — but all of them had failed
        before, so it is the jobs, not the run. "Nothing succeeded" alone
        exempted this queue forever."""
        h.seed({"1": {"status": "failed", "error": "earlier"},
                "2": {"status": "failed", "error": "earlier"}})
        h.failing.update(Acme=self.CUT_OFF, Globex=self.CUT_OFF)
        for _ in range(eval_mod.MAX_ATTEMPTS):
            h.run()
        assert {j: h.jobs()[j]["status"] for j in ("1", "2")} == {"1": "abandoned", "2": "abandoned"}

    def test_a_transient_failure_never_counts(self, h):
        exc = h.failing["Acme"] = RuntimeError("Error code: 429 - rate limit exceeded")
        runs = eval_mod.MAX_ATTEMPTS + 1
        for _ in range(runs):
            h.run()
        job = h.jobs()["1"]
        assert job["status"] == "failed" and "attempts" not in job
        assert job["error"] == str(exc)
        assert h.calls.count("Acme") == runs         # still re-queued every run

    def test_a_run_mostly_failing_for_the_first_time_counts_for_nobody(self, h, capsys):
        # One failure from the cap, and then an effort setting that thinks past
        # the output cap cuts every answer off, fresh jobs' too: no run like that
        # may be the one that abandons it.
        h.seed({"1": {"status": "failed", "attempts": 2, "error": "earlier"}})
        h.failing.update(Acme=self.CUT_OFF, Globex=self.CUT_OFF)
        h.run()
        jobs = h.jobs()
        assert (jobs["1"]["status"], jobs["1"]["attempts"]) == ("failed", 2)
        assert "attempts" not in jobs["2"]
        assert "2 of 2 jobs failed the same way" in capsys.readouterr().out

        # The rule is about the run, not a pardon: once it is the same jobs
        # failing again, they are counted, and the stuck one is abandoned.
        h.run()
        jobs = h.jobs()
        assert (jobs["1"]["status"], jobs["1"]["attempts"]) == ("abandoned", 3)
        assert jobs["2"]["attempts"] == 1

    def test_retry_abandoned_brings_a_job_back_with_a_fresh_allowance(self, h, capsys):
        h.seed({"1": {"status": "abandoned", "attempts": 3, "error": "old"},
                "2": {"status": "completed"}})
        h.failing["Acme"] = IncompleteResponse("anthropic returned empty content (stop_reason=refusal)")
        h.run(retry_abandoned=True)
        assert "--retry-abandoned: 1 abandoned job(s) back in the queue" in capsys.readouterr().out
        assert h.calls == ["Acme"]
        job = h.jobs()["1"]
        assert (job["status"], job["attempts"]) == ("failed", 1)   # not straight back to 3
        assert abandoned_count(h.career_ops) == 0

        del h.failing["Acme"]
        assert h.run().processed == 1
        job = h.jobs()["1"]
        assert job["status"] == "completed" and "error" not in job

    @pytest.mark.skipif(sys.platform == "win32", reason="signal delivery to the main thread is POSIX")
    @pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
    def test_an_interrupted_run_still_charges_what_failed(self, h, monkeypatch, name):
        """A run cut short every time (a timeout, a cancel) must still move a
        stuck job's count, or it is re-queued at the head of the queue forever."""
        import signal
        import time
        h.failing["Acme"] = self.CUT_OFF
        monkeypatch.setattr(os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))
        stopped = []
        monkeypatch.setattr(eval_mod.cli_caller, "stop_all", lambda: stopped.append(True))
        before = signal.getsignal(getattr(signal, name))
        h.seed({"2": {"status": "failed", "error": "earlier"}})

        def interrupt_on_globex(system, user):
            if "Acme" in user:
                h.calls.append("Acme")
                raise self.CUT_OFF
            time.sleep(1.5)                # let the run record Acme's failure first
            os.kill(os.getpid(), getattr(signal, name))
            time.sleep(1.0)
            return self.ANSWER

        monkeypatch.setattr(eval_mod, "_build_caller", lambda provider, model: interrupt_on_globex)
        with pytest.raises(SystemExit):
            h.run()
        assert h.jobs()["1"]["attempts"] == 1
        # Globex was in flight: it is as it was before the run, not fresh.
        assert (h.jobs()["2"]["status"], h.jobs()["2"]["error"]) == ("failed", "earlier")
        assert stopped, "an agent CLI call would have outlived the run"
        assert signal.getsignal(getattr(signal, name)) == before

    def test_an_incomplete_answer_is_a_counted_failure(self, h):
        """#204: an answer missing <report> or <tracker_tsv> was recorded as
        completed, so nothing ever re-queued it. It is now this job's failure,
        counted like a cut-off, and it leaves no report behind."""
        # Failed before, so in this two-job queue the failure is the job's, not
        # the run's (#206's fresh-failures rule).
        h.seed({"1": {"status": "failed", "error": "earlier"}})
        h.answers = {"Acme": "<evaluation><report># R</report><summary>{}</summary></evaluation>"}
        h.run()
        job = h.jobs()["1"]
        assert (job["status"], job["attempts"]) == ("failed", 1)
        assert "no <tracker_tsv>" in job["error"]
        assert h.jobs()["2"]["status"] == "completed"
        # Globex's report only: Acme's half-answer wrote nothing.
        assert [p.name.split("-")[:2] for p in (h.career_ops / "reports").glob("*")] == [
            ["002", "globex"]]

    def test_a_revival_is_saved_even_when_the_run_stops_early(self, h, monkeypatch):
        """The log line says the jobs are back; an early return (an expired key)
        must not leave the cached state saying they are not."""
        h.seed({"1": {"status": "abandoned", "attempts": 3, "error": "old"}})
        monkeypatch.setattr(eval_mod, "_check_provider", lambda p: "ANTHROPIC_API_KEY not set")
        h.run(retry_abandoned=True)
        assert (h.jobs()["1"]["status"], h.jobs()["1"]["attempts"]) == ("failed", 0)

    @staticmethod
    def _dead_key(n):
        return RuntimeError(f"401 invalid x-api-key (request_id: req_011CiFYb{n}, "
                            "path: /v1/messages, type: authentication_error)")

    def test_a_run_whose_every_evaluation_failed_says_so(self, h):
        h.failing.update(Acme=self._dead_key(1), Globex=self._dead_key(2))
        # A second early: Windows' clock can stand still for this whole run, and
        # one that did not end after its start reads as an earlier run's.
        before = time.time() - 1
        result = h.run()
        failure = result.failure
        assert result == EvalRun(0, failure=failure)
        assert failure.startswith(
            "Every evaluation failed (2), most often with: 401 invalid x-api-key (request_id: req_011")
        # What the digest reads back, dated so an older run's is not taken for it.
        assert run_failure(h.career_ops, str(before)) == failure
        assert run_failure(h.career_ops, str(before + 3600)) == ""
        # The jobs keep their own errors, are not charged for it, and come back.
        assert "req_011CiFYb1" in h.jobs()["1"]["error"] and "attempts" not in h.jobs()["1"]
        h.failing.clear()
        assert h.run() == EvalRun(2)
        assert run_failure(h.career_ops, str(before)) == ""

    def test_one_success_is_not_a_failed_run(self, h):
        h.failing["Acme"] = self._dead_key(1)
        assert h.run() == EvalRun(1)
        assert run_failure(h.career_ops, "1") == ""

    def test_a_quiet_day_with_only_a_refused_posting_is_not_a_failed_run(self, h):
        """The job's trouble, counted against it: the daily must not go red over
        one posting the model will not read. The same refusals from postings
        never tried before are the run's trouble, and do."""
        refused = IncompleteResponse("anthropic returned empty content (stop_reason=refusal)")
        h.failing.update(Acme=refused, Globex=refused)
        assert h.run().failure.startswith("Every evaluation failed (2)")   # both fresh
        assert h.run() == EvalRun(0)                                       # both stuck
        assert h.jobs()["1"]["attempts"] == 1
        h.failing["Globex"] = self._dead_key(1)                            # and now the key
        assert h.run().failure.startswith("Every evaluation failed (2)")

    def test_no_recorded_error_carries_a_key(self, h, monkeypatch, capsys):
        # A key pasted with a line break: httpx quotes it back, escaped.
        monkeypatch.setenv("GEMINI_API_KEY", "AIzaFirstHalf\nSecondHalf99")
        h.failing.update(dict.fromkeys(
            ("Acme", "Globex"), RuntimeError("Illegal header value b'AIzaFirstHalf\\nSecondHalf99'")))
        assert h.run().failure.endswith("Illegal header value b'[key]\\n[key]'")
        for text in (json.dumps(h.jobs()), capsys.readouterr().out):
            assert "[key]" in text and "FirstHalf" not in text and "SecondHalf99" not in text

    def test_the_error_named_is_the_commonest_on_one_short_line(self):
        said = eval_mod._all_failed
        # No two quota errors are the same string; two timeouts are.
        quota = [f"429 RESOURCE_EXHAUSTED\n Please retry in {n}.5s." for n in range(98)]
        assert said(["Request timed out."] * 2 + quota) == (
            "Every evaluation failed (100), most often with: "
            "429 RESOURCE_EXHAUSTED Please retry in 0.5s.")
        assert said([""]).endswith("(1), most often with: no error text")
        assert said(["x" * 5000]).endswith("x…") and len(said(["x" * 5000])) < 400

    @pytest.mark.parametrize("exc,countable", [
        pytest.param(IncompleteResponse("anthropic returned empty content (stop_reason=refusal)"),
                     True, id="incomplete-response"),
        pytest.param(RuntimeError("Error code: 429 - rate limit exceeded"), False, id="429"),
        pytest.param(RuntimeError("Error code: 500 - internal server error"), False, id="500"),
        pytest.param(RuntimeError("Request timed out."), False, id="timeout"),
        # A degraded endpoint answering 200 with nothing is not the job's fault,
        # and neither is a config error, which hits every job.
        pytest.param(RuntimeError("provider returned empty content"), False, id="bare-empty-content"),
        pytest.param(RuntimeError("anthropic returned empty content (stop_reason=end_turn)"),
                     False, id="empty-but-ended-naturally"),
        pytest.param(RuntimeError("Error code: 404 - model not found"), False, id="config-error"),
    ])
    def test_which_failures_count(self, exc, countable):
        assert eval_mod._is_countable_failure(exc) is countable

    def test_the_module_entry_point_takes_the_flag(self):
        assert eval_mod._parse_argv(["--retry-abandoned"]).retry_abandoned is True
        assert eval_mod._parse_argv([]).retry_abandoned is False


class TestRunStop:
    """A run stops sending jobs when every later one would meet the same end: a
    plan limit at once, and (#266) the same run-wide error on RUN_STOP_AFTER
    jobs with nothing evaluated. Driven through run() with a fake provider, one
    worker, so what was sent is exactly `h.calls`."""

    JOBS = 8
    LIMIT = PlanLimitReached("Claude plan limit: You've hit your session limit · resets 3:45pm")

    @pytest.fixture
    def h(self, tmp_path, monkeypatch):
        def caller(system, user):
            n = int(re.search(r"Company(\d\d)", user).group(1))
            h.calls.append(n)
            if n in h.failing:
                raise h.failing[n]
            return TestFailureAllowance.ANSWER

        rows = [f"{n}\thttps://a.com/{n}\tCompany{n:02d}\tDev" for n in range(1, self.JOBS + 1)]
        h = _harness(monkeypatch, _queued_career_ops(tmp_path, rows=rows), caller)
        h.fail = lambda exc, *jobs: h.failing.update(
            dict.fromkeys(jobs or range(1, self.JOBS + 1), exc))
        return h

    def test_a_plan_limit_stops_the_run_and_the_next_does_only_the_rest(self, h, capsys):
        h.fail(self.LIMIT, *range(3, 9))
        assert h.run() == EvalRun(2)                    # some were evaluated: not a failed run
        assert h.calls == [1, 2, 3]
        jobs = h.jobs()
        assert [jobs[str(n)]["status"] for n in (1, 2)] == ["completed", "completed"]
        for n in range(3, 9):
            assert jobs[str(n)]["status"] == "pending"
            assert "attempts" not in jobs[str(n)] and "error" not in jobs[str(n)]
        out = capsys.readouterr().out
        assert (f"[batch-eval] stopped: {self.LIMIT} — 6 job(s) not evaluated, "
                "still queued for the next run.\n") in out
        assert "FAILED" not in out

        h.failing.clear()
        h.calls.clear()
        assert h.run() == EvalRun(6)
        assert h.calls == [3, 4, 5, 6, 7, 8]

    def test_a_plan_limit_before_anything_is_a_failed_run(self, h):
        h.fail(self.LIMIT)
        before = time.time() - 1        # early, for Windows' coarse clock, as above
        assert h.run() == EvalRun(0, failure=str(self.LIMIT))
        assert run_failure(h.career_ops, str(before)) == str(self.LIMIT)
        assert h.calls == [1]

    def test_a_job_never_sent_stays_as_it_was(self, h):
        h.seed({"5": {"status": "failed", "attempts": 2, "error": "earlier"}})
        h.fail(self.LIMIT)
        h.run()
        job = h.jobs()["5"]
        assert (job["status"], job["attempts"], job["error"]) == ("failed", 2, "earlier")

    def test_a_plan_limit_is_never_retried_or_failed_over(self):
        exc = PlanLimitReached("429: rate limit; request timed out")
        assert not _is_transient_provider_error(exc)
        calls = []

        def caller(system, user):
            calls.append(1)
            raise exc

        with pytest.raises(PlanLimitReached):
            _call_with_retry(caller, "s", "u", sleep=lambda s: calls.append("slept"))
        assert calls == [1]

    @pytest.mark.parametrize("error", [
        pytest.param("Error code: 401 - invalid x-api-key (request_id: req_{n})", id="bad-key"),
        pytest.param("Error code: 404 - model: nope-1 not_found_error", id="bad-model"),
        pytest.param("Connection error: connection refused", id="dead-host"),
    ])
    def test_the_same_run_wide_error_stops_the_run(self, h, capsys, error):
        for n in range(1, 9):
            h.failing[n] = RuntimeError(error.format(n=n))
        result = h.run()
        assert h.calls == [1, 2, 3]
        assert result.failure.startswith("Every evaluation failed (3), most often with: ")
        assert result.failure.endswith(" (5 more not tried)")
        jobs = h.jobs()
        assert [jobs[str(n)]["status"] for n in range(1, 9)] == ["failed"] * 3 + ["pending"] * 5
        assert not any("attempts" in j for j in jobs.values())
        out = capsys.readouterr().out
        assert "5 job(s) not evaluated" in out and "Check the API key, the model" in out

    def test_a_request_too_large_for_the_plan_stops_it_too(self, h):
        """Groq's 413 calls itself rate_limit_exceeded, so it is retried as a
        rate limit, but it is as large on the next job (#223)."""
        class TooLarge(Exception):
            status_code = 413

        h.fail(TooLarge("Error code: 413 - rate_limit_exceeded: Request too large, "
                        "Limit 6000, Requested 9500"))
        h.run()
        assert h.calls == [1, 2, 3]

    def test_postings_stuck_at_the_head_stop_the_first_run_only(self, h):
        """Three over-long postings look like a run-wide error until they are
        known to have failed before. Without that rule they would stop every
        run for good."""
        h.fail(RuntimeError("Error code: 400 - prompt is too long"), 1, 2, 3)
        h.run()
        assert h.calls == [1, 2, 3]
        h.calls.clear()
        assert h.run() == EvalRun(5)
        assert h.calls == [1, 2, 3, 4, 5, 6, 7, 8]

    @pytest.mark.parametrize("exc", [
        pytest.param(RuntimeError("Error code: 429 - rate limit exceeded"), id="rate-limit"),
        pytest.param(RuntimeError("Error code: 500 - internal server error"), id="5xx"),
        pytest.param(IncompleteResponse("x returned empty content (finish_reason=length)"),
                     id="cut-off"),
    ])
    def test_errors_that_clear_or_count_never_stop_it(self, h, exc):
        h.fail(exc)
        h.run()
        assert sorted(set(h.calls)) == list(range(1, 9))

    def test_one_success_keeps_the_run_going(self, h):
        h.fail(RuntimeError("Error code: 401 - invalid x-api-key"), *range(2, 9))
        assert h.run() == EvalRun(1)
        assert h.calls == list(range(1, 9))

    def test_different_errors_do_not_add_up(self, h):
        for n in range(1, 9):       # four kinds, two jobs each
            h.failing[n] = RuntimeError(
                f"Error code: 400 - {('alpha', 'beta', 'gamma', 'delta')[(n - 1) % 4]}")
        h.run()
        assert h.calls == list(range(1, 9))


class TestAgentCliProvider:
    """`claude-code` end to end through run(), against the stub `claude` (#299)."""

    @pytest.fixture
    def career_ops(self, tmp_path, monkeypatch):
        _around_the_model(monkeypatch)
        return _queued_career_ops(tmp_path)

    def test_it_is_only_used_when_named(self, claude_stub, monkeypatch):
        assert eval_mod._detect_provider() is None
        assert "claude-code" not in _PROVIDER_KEYS
        monkeypatch.setenv("BATCH_PROVIDER", "claude-code")
        assert eval_mod._detect_provider() == "claude-code"
        assert _check_provider("claude-code") is None

    def test_a_missing_cli_is_said_and_fails_the_run(self, career_ops, monkeypatch, tmp_path,
                                                     capsys):
        monkeypatch.setenv("PATH", str(tmp_path / "nothing-here"))
        result = run(career_ops, provider="claude-code")
        assert result.processed == 0 and "not on PATH" in result.failure
        assert "not on PATH" in capsys.readouterr().err

    def test_a_run_evaluates_on_the_plan_two_at_a_time(self, career_ops, claude_stub, monkeypatch,
                                                       capsys):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-never-sent")
        monkeypatch.setenv("ANTHROPIC_EFFORT", "low")
        claude_stub.set(claude_stub.answer(TestFailureAllowance.ANSWER))
        assert run(career_ops, provider="claude-code", concurrency=9) == EvalRun(2)
        assert "model=claude-opus-5-6 | workers=2" in capsys.readouterr().out
        calls = claude_stub.records()
        assert len(calls) == 2
        for call in calls:
            assert call["system"] == "SYSTEM"
            assert call["argv"][call["argv"].index("--effort") + 1] == "low"
            assert "ANTHROPIC_API_KEY" not in call["env"]

    def test_a_sign_in_that_would_bill_a_key_sends_nothing(self, career_ops, claude_stub):
        claude_stub.set(auth={"loggedIn": True, "authMethod": "api_key"})
        result = run(career_ops, provider="claude-code")
        assert result.processed == 0 and "would bill api_key" in result.failure
        assert claude_stub.records() == []

    def test_a_plan_limit_stops_the_run_and_charges_nothing(self, career_ops, claude_stub,
                                                            capsys):
        claude_stub.set(claude_stub.failure("You've hit your session limit · resets 3:45pm",
                                            status=429))
        result = run(career_ops, provider="claude-code", concurrency=1)
        assert result.processed == 0 and "session limit" in result.failure
        assert len(claude_stub.records()) == 1
        for job in _state_jobs(career_ops).values():
            assert job["status"] == "pending"
            assert "attempts" not in job and "error" not in job
        assert "2 job(s) not evaluated" in capsys.readouterr().out

    def test_a_run_wide_failure_points_at_the_sign_in_not_a_key(self, claude_stub, monkeypatch,
                                                               tmp_path, capsys):
        _around_the_model(monkeypatch)
        career_ops = _queued_career_ops(
            tmp_path,
            rows=[f"{n}\thttps://example.com/{n}\tAcme\tEng" for n in range(1, 6)])
        claude_stub.set(claude_stub.failure("model not found", status=404))
        result = run(career_ops, provider="claude-code", concurrency=1)
        assert result.processed == 0
        assert len(claude_stub.records()) == 3      # of 5 queued
        out = capsys.readouterr().out
        assert "Check Claude Code's sign-in and the model." in out
        assert "API key" not in out

    @pytest.mark.parametrize("setting, seconds", [(None, 600.0), ("90", 90.0)])
    def test_it_gets_longer_than_an_api_to_answer(self, monkeypatch, setting, seconds):
        seen = {}
        monkeypatch.delenv("LLM_TIMEOUT", raising=False)
        if setting:
            monkeypatch.setenv("LLM_TIMEOUT", setting)
        monkeypatch.setattr(eval_mod.cli_caller, "build",
                            lambda cli, model, **kwargs: seen.update(kwargs))
        eval_mod._build_single_caller("claude-code", "claude-opus-5-6")
        assert seen["timeout"] == seconds
        assert eval_mod._llm_timeout() == float(setting or 180)


class TestEvalLock:
    """Single-flight across processes — two concurrent evaluations (a forgotten
    background run + a fresh one) contend on the state file."""

    def test_refuses_when_lock_held_by_live_pid(self, tmp_path, capsys):
        import os
        lock = tmp_path / "batch" / ".eval-lock"
        lock.parent.mkdir(parents=True)
        # A pid that is definitely alive and is NOT us: use our parent's? Use a
        # real child process held open briefly.
        import subprocess, sys, textwrap
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
        try:
            lock.write_text(str(child.pid), encoding="utf-8")
            assert run(tmp_path) == EvalRun(0)
            assert "already running" in capsys.readouterr().err
            assert lock.exists()          # we must not remove someone else's lock
        finally:
            child.kill()

    def test_stale_lock_taken_over_and_released(self, tmp_path, monkeypatch, capsys):
        import subprocess, sys
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        lock = tmp_path / "batch" / ".eval-lock"
        lock.parent.mkdir(parents=True)
        lock.write_text(str(dead.pid), encoding="utf-8")
        monkeypatch.setenv("BATCH_PROVIDER", "anthropic")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
        assert run(tmp_path) == EvalRun(0)  # proceeds to "no batch-input.tsv"
        out = capsys.readouterr()
        assert "already running" not in out.err
        assert not lock.exists()           # released on exit

    def test_pid_alive(self):
        import os, subprocess, sys
        from pipeline.batch_evaluate import _pid_alive
        assert _pid_alive(os.getpid()) is True
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        assert _pid_alive(dead.pid) is False
        assert _pid_alive(0) is False


class TestCallWithRetry:
    """Test the exponential-backoff retry wrapper."""

    def test_succeeds_on_first_try(self):
        calls = []
        def fake_caller(system, user):
            calls.append((system, user))
            return "ok"
        result = _call_with_retry(fake_caller, "sys", "usr", sleep=lambda _: None)
        assert result == "ok"
        assert len(calls) == 1

    def test_retries_on_rate_limit_then_succeeds(self):
        calls = []
        sleeps: list[float] = []
        def fake_caller(system, user):
            calls.append(len(calls))
            if len(calls) <= 2:
                raise Exception("429 Too Many Requests")
            return "ok-after-retries"
        result = _call_with_retry(
            fake_caller, "sys", "usr",
            max_attempts=5, base_delay=1.0, sleep=lambda s: sleeps.append(s),
        )
        assert result == "ok-after-retries"
        assert len(calls) == 3  # failed twice, succeeded on attempt 3
        # Two sleeps (after attempts 1 and 2). Exponential backoff: ~1s then ~2s
        # plus 0–0.5s jitter on each.
        assert len(sleeps) == 2
        assert 1.0 <= sleeps[0] <= 1.5
        assert 2.0 <= sleeps[1] <= 2.5

    def test_gives_up_after_max_attempts(self):
        calls = []
        def fake_caller(system, user):
            calls.append(1)
            raise Exception("rate limit hit")
        with pytest.raises(Exception, match="rate limit"):
            _call_with_retry(
                fake_caller, "sys", "usr",
                max_attempts=3, base_delay=0.1, sleep=lambda _: None,
            )
        assert len(calls) == 3  # tried exactly max_attempts times

    def test_pacer_wait_is_not_charged_to_the_job_budget(self):
        """#148: a job that queued 599.6s on OUR token budget, then met a
        transient 429, still gets its backoff — the wait is credited back."""
        st, mono, _ = fake_clock()
        calls = []

        def paced_then_busy(system, user):
            calls.append(1)
            if len(calls) == 1:
                st["t"] += 599.6                      # the pacer slept this long…
                gl.record_pacer_wait(599.6)          # …and said so
                raise Exception("429 Too Many Requests")
            return "ok"
        out = _call_with_retry(paced_then_busy, "s", "u", budget=600.0, base_delay=1.0,
                               sleep=lambda s: None, monotonic=mono)
        assert out == "ok" and len(calls) == 2

    @pytest.mark.parametrize("stale_credit", [0.0, 10_000.0],
                             ids=["control", "a previous job's wait is not inherited"])
    def test_provider_slowness_still_counts_against_the_budget(self, stale_credit):
        # The control: the same elapsed time with NO pacer wait recorded for
        # THIS job is the provider's, and the deadline holds — also when a
        # paced call that succeeded earlier on this thread left a credit behind.
        gl.record_pacer_wait(stale_credit)
        st, mono, _ = fake_clock()

        def slow_then_busy(system, user):
            st["t"] += 599.6
            raise Exception("429 Too Many Requests")
        with pytest.raises(Exception, match="429"):
            _call_with_retry(slow_then_busy, "s", "u", budget=600.0, base_delay=1.0,
                             sleep=lambda s: None, monotonic=mono)

    def test_non_rate_limit_error_raises_immediately(self):
        calls = []
        def fake_caller(system, user):
            calls.append(1)
            raise ValueError("invalid api key")
        with pytest.raises(ValueError, match="invalid api key"):
            _call_with_retry(
                fake_caller, "sys", "usr",
                max_attempts=5, sleep=lambda _: None,
            )
        # Only one call — no retry for non-rate-limit errors
        assert len(calls) == 1

    def test_exponential_backoff_doubles_each_attempt(self):
        sleeps: list[float] = []
        def fake_caller(system, user):
            raise Exception("429")
        with pytest.raises(Exception):
            _call_with_retry(
                fake_caller, "sys", "usr",
                max_attempts=5, base_delay=1.0, sleep=lambda s: sleeps.append(s),
            )
        # 4 sleeps (between 5 attempts). Base delays double: 1, 2, 4, 8 with jitter.
        assert len(sleeps) == 4
        assert 1.0 <= sleeps[0] <= 1.5
        assert 2.0 <= sleeps[1] <= 2.5
        assert 4.0 <= sleeps[2] <= 4.5
        assert 8.0 <= sleeps[3] <= 8.5

    def test_passes_system_and_user_through(self):
        captured = []
        def fake_caller(system, user):
            captured.append((system, user))
            return "ok"
        _call_with_retry(fake_caller, "my-system", "my-user", sleep=lambda _: None)
        assert captured == [("my-system", "my-user")]


class TestOpenAICompatibleProviders:
    """Test the deepinfra/openrouter providers and the OPENAI_BASE_URL
    escape hatch. These all route through `_build_openai_compat_caller`,
    but with different (base_url, api_key) pairs depending on provider."""

    def test_deepinfra_in_provider_defaults(self):
        from pipeline.batch_evaluate import PROVIDER_DEFAULTS
        assert "deepinfra" in PROVIDER_DEFAULTS
        # Model ID should look like an HF-style path (matches DeepInfra convention)
        assert "/" in PROVIDER_DEFAULTS["deepinfra"]

    def test_openrouter_in_provider_defaults(self):
        from pipeline.batch_evaluate import PROVIDER_DEFAULTS
        assert "openrouter" in PROVIDER_DEFAULTS
        assert "/" in PROVIDER_DEFAULTS["openrouter"]

    def test_deepinfra_in_provider_keys_for_auto_detect(self):
        from pipeline.batch_evaluate import _PROVIDER_KEYS
        assert _PROVIDER_KEYS["deepinfra"] == "DEEPINFRA_API_KEY"

    def test_openrouter_in_provider_keys_for_auto_detect(self):
        from pipeline.batch_evaluate import _PROVIDER_KEYS
        assert _PROVIDER_KEYS["openrouter"] == "OPENROUTER_API_KEY"

    def test_auto_detect_picks_deepinfra_over_openai(self, monkeypatch):
        # Detection order pins deepinfra ahead of openai. With both keys set
        # the auto-detect picks deepinfra unless BATCH_PROVIDER overrides.
        for key in ("BATCH_PROVIDER", "GEMINI_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("DEEPINFRA_API_KEY", "dkey")
        monkeypatch.setenv("OPENAI_API_KEY", "okey")
        assert _detect_provider() == "deepinfra"

    def test_auto_detect_picks_openrouter_over_openai(self, monkeypatch):
        for key in ("BATCH_PROVIDER", "GEMINI_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY", "DEEPINFRA_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("OPENROUTER_API_KEY", "rkey")
        monkeypatch.setenv("OPENAI_API_KEY", "okey")
        assert _detect_provider() == "openrouter"

    def test_check_provider_returns_error_when_deepinfra_key_missing(self, monkeypatch):
        monkeypatch.delenv("DEEPINFRA_API_KEY", raising=False)
        err = _check_provider("deepinfra")
        assert err is not None
        assert "DEEPINFRA_API_KEY" in err

    def test_check_provider_returns_error_when_openrouter_key_missing(self, monkeypatch):
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        err = _check_provider("openrouter")
        assert err is not None
        assert "OPENROUTER_API_KEY" in err

    def test_build_caller_for_deepinfra_uses_correct_base_url(self, monkeypatch, mocker):
        # Stub the underlying _build_openai_compat_caller so we can capture
        # the (api_key, base_url) it was called with without actually hitting
        # any network or requiring the openai SDK at test time.
        monkeypatch.setenv("DEEPINFRA_API_KEY", "test-deepinfra-key")
        mock_build = mocker.patch.object(eval_mod, "_build_openai_compat_caller", return_value=lambda s, u: "fake")
        eval_mod._build_caller("deepinfra", "some-model")
        kwargs = mock_build.call_args.kwargs
        assert kwargs["api_key"] == "test-deepinfra-key"
        assert kwargs["base_url"] == "https://api.deepinfra.com/v1/openai"
        assert mock_build.call_args.args[0] == "some-model"

    def test_build_caller_for_openrouter_uses_correct_base_url(self, monkeypatch, mocker):
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key")
        mock_build = mocker.patch.object(eval_mod, "_build_openai_compat_caller", return_value=lambda s, u: "fake")
        eval_mod._build_caller("openrouter", "some-model")
        kwargs = mock_build.call_args.kwargs
        assert kwargs["api_key"] == "test-or-key"
        assert kwargs["base_url"] == "https://openrouter.ai/api/v1"

    def test_openai_base_url_escape_hatch_overrides_default(self, monkeypatch, mocker):
        # The "openai" provider should respect OPENAI_BASE_URL when set,
        # letting users point it at any OpenAI-compatible endpoint.
        monkeypatch.setenv("OPENAI_API_KEY", "key")
        monkeypatch.setenv("OPENAI_BASE_URL", "https://my.proxy.example/v1")
        mock_build = mocker.patch.object(eval_mod, "_build_openai_compat_caller", return_value=lambda s, u: "fake")
        eval_mod._build_caller("openai", "gpt-4o-mini")
        assert mock_build.call_args.kwargs["base_url"] == "https://my.proxy.example/v1"

    def test_openai_uses_default_base_url_when_unset(self, monkeypatch, mocker):
        # Without OPENAI_BASE_URL, the openai provider passes base_url=None so
        # the SDK uses its built-in default (https://api.openai.com/v1).
        monkeypatch.setenv("OPENAI_API_KEY", "key")
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        mock_build = mocker.patch.object(eval_mod, "_build_openai_compat_caller", return_value=lambda s, u: "fake")
        eval_mod._build_caller("openai", "gpt-4o-mini")
        assert mock_build.call_args.kwargs["base_url"] is None

    def test_openai_treats_empty_base_url_as_unset(self, monkeypatch, mocker):
        # Same defensive behavior as the BATCH_MODEL fix: GHA workflow YAML
        # `${{ vars.X || '' }}` produces empty strings, which `or None`
        # correctly collapses to None instead of sending "" as a URL.
        monkeypatch.setenv("OPENAI_API_KEY", "key")
        monkeypatch.setenv("OPENAI_BASE_URL", "")
        mock_build = mocker.patch.object(eval_mod, "_build_openai_compat_caller", return_value=lambda s, u: "fake")
        eval_mod._build_caller("openai", "gpt-4o-mini")
        assert mock_build.call_args.kwargs["base_url"] is None


class TestFreeTierPacing:
    """_build_caller wraps the caller with gemini_limits.paced_caller, so eval +
    tailoring + cover-letters all conform to the free-tier RPM through one place."""

    def test_build_caller_applies_pacing_when_conforming(self, monkeypatch):
        sentinel = lambda *a, **k: "RESULT"
        monkeypatch.setattr(eval_mod, "_build_single_caller", lambda *a, **k: sentinel)

        # conforming OFF → returned unwrapped
        monkeypatch.delenv("GEMINI_FREE_TIER", raising=False)
        assert eval_mod._build_caller("gemini", "gemini-2.5-flash") is sentinel

        # conforming ON + free-tier model → wrapped, but still calls through
        monkeypatch.setenv("GEMINI_FREE_TIER", "true")
        wrapped = eval_mod._build_caller("gemini", "gemini-2.5-flash")
        assert wrapped is not sentinel
        assert wrapped() == "RESULT"

    def test_chain_members_are_paced_by_their_own_limits(self, monkeypatch):
        """#147 in one assertion. The documented chain answers from gemma once
        flash is spent; lead-pacing held gemma (16K TPM) to flash's 250K budget.
        Real pacers on a fake clock: the second 8K-token evaluation must wait
        out gemma's token window (t=60), not flash's RPM spacing (t=12)."""
        monkeypatch.setenv("GEMINI_FREE_TIER", "true")
        st = real_pacers_on_fake_clock(monkeypatch)

        def overloaded(system, user):
            raise Exception("429 Too Many Requests")
        monkeypatch.setattr(eval_mod, "_build_single_caller",
                            lambda provider, model, disable_thinking=False:
                                overloaded if model == "gemini-2.5-flash" else (lambda s, u: "from gemma"))
        chain = eval_mod._build_caller("gemini", "gemini-2.5-flash,gemma-4-26b-a4b-it")
        prompt = "x" * 32_000                          # 8,000 tokens
        assert chain("", prompt) == "from gemma"
        assert chain("", prompt) == "from gemma"
        # flash's 5 RPM spaces its (failing) attempt by 12s; gemma's 16K TPM then
        # holds the second real request until the first's window has aged out.
        assert st["sleeps"] == [12.0, 48.0] and st["t"] == 60.0

    def test_each_member_gets_its_own_pacer(self, monkeypatch):
        monkeypatch.setenv("GEMINI_FREE_TIER", "true")
        monkeypatch.setattr(eval_mod, "_build_single_caller", lambda *a, **k: (lambda s, u: "R"))
        paced_for = []
        monkeypatch.setattr(gl, "paced_caller",
                            lambda caller, model: paced_for.append(model) or caller)
        eval_mod._build_caller("gemini", "gemini-2.5-flash,gemma-4-26b-a4b-it")
        assert paced_for == ["gemini-2.5-flash", "gemma-4-26b-a4b-it"]   # not the lead alone

    def test_build_caller_no_pacing_for_paid_model(self, monkeypatch):
        sentinel = lambda *a, **k: "RESULT"
        monkeypatch.setattr(eval_mod, "_build_single_caller", lambda *a, **k: sentinel)
        monkeypatch.setenv("GEMINI_FREE_TIER", "true")
        assert eval_mod._build_caller("openai", "gpt-4o-mini") is sentinel

    def test_run_eval_caps_pending_to_rpd_when_conforming(self, tmp_path, monkeypatch, capsys):
        # dry_run returns after the cap (before the caller/executor), so it's a
        # clean seam to verify _run_eval honors the free-tier daily cap.
        co = tmp_path / "career-ops"
        (co / "batch").mkdir(parents=True)
        (co / "batch" / "batch-input.tsv").write_text("x", encoding="utf-8")  # must exist
        monkeypatch.setattr(eval_mod, "load_state", lambda p: {})
        rows = [{"id": str(i), "source": "s", "notes": "n"} for i in range(50)]
        monkeypatch.setattr(eval_mod, "load_pending", lambda bi, st: list(rows))
        monkeypatch.setenv("GEMINI_FREE_TIER", "true")

        n = eval_mod._run_eval(co, provider="gemini", model="gemini-2.5-flash", dry_run=True).processed
        assert n == 20                                   # capped from 50 (RPD)
        err = capsys.readouterr().err
        assert "30 deferred" in err
        # The capacity warning prints even when the cap fires. It used to be the
        # else-branch of the deferral message, so the biggest queue — the one
        # most in need of the number — was the only case that never heard it.
        assert "gets through ~20 evaluations/day" in err

    def test_run_eval_no_cap_when_not_conforming(self, tmp_path, monkeypatch):
        co = tmp_path / "career-ops"
        (co / "batch").mkdir(parents=True)
        (co / "batch" / "batch-input.tsv").write_text("x", encoding="utf-8")
        monkeypatch.setattr(eval_mod, "load_state", lambda p: {})
        rows = [{"id": str(i), "source": "s", "notes": "n"} for i in range(50)]
        monkeypatch.setattr(eval_mod, "load_pending", lambda bi, st: list(rows))
        monkeypatch.delenv("GEMINI_FREE_TIER", raising=False)

        n = eval_mod._run_eval(co, provider="gemini", model="gemini-2.5-flash", dry_run=True).processed
        assert n == 50                                   # no cap

    def test_run_eval_cap_sums_failover_chain(self, tmp_path, monkeypatch, capsys):
        co = tmp_path / "career-ops"
        (co / "batch").mkdir(parents=True)
        (co / "batch" / "batch-input.tsv").write_text("x", encoding="utf-8")
        monkeypatch.setattr(eval_mod, "load_state", lambda p: {})
        rows = [{"id": str(i), "source": "s", "notes": "n"} for i in range(50)]
        monkeypatch.setattr(eval_mod, "load_pending", lambda bi, st: list(rows))
        monkeypatch.setenv("GEMINI_FREE_TIER", "true")
        # chain of two 20-RPD models → summed cap 40
        n = eval_mod._run_eval(co, provider="gemini",
                               model="gemini-2.5-flash,gemini-3.5-flash", dry_run=True).processed
        assert n == 40
        assert "10 deferred" in capsys.readouterr().err


class TestEvalUsesSharedPromptBuilder:
    """_run_eval builds its system prompt via the shared eval_system_prompt helper
    — the single candidate-profile resolution point, so the batch path and the UI
    add-job path can't diverge. The spy stops the run right at that call, so no
    provider is hit; PROFILE.md-vs-seeds resolution is covered by
    test_batch_common.TestEvalSystemPrompt."""

    class _Stop(Exception):
        pass

    def _career_ops(self, tmp_path):
        career_ops = tmp_path / "career-ops"
        (career_ops / "batch").mkdir(parents=True)   # the spy stops before tracker-additions is touched
        with open(career_ops / "batch" / "batch-input.tsv", "w", newline="", encoding="utf-8") as f:
            f.write("id\turl\tsource\tnotes\n1\thttps://a.com\tAcme\tEng\n")
        (career_ops / "cv.md").write_text("# CV", encoding="utf-8")
        return career_ops

    def test_run_eval_delegates_to_eval_system_prompt(self, tmp_path, monkeypatch):
        career_ops = self._career_ops(tmp_path)
        monkeypatch.setattr(eval_mod, "_check_provider", lambda p: None)
        captured = {}

        def spy(co):
            captured["career_ops"] = co
            raise self._Stop()

        monkeypatch.setattr(eval_mod, "eval_system_prompt", spy)
        with pytest.raises(self._Stop):
            eval_mod._run_eval(career_ops, provider="anthropic")
        # subscript, not .get: a dropped eval_system_prompt call → KeyError → fail
        assert captured["career_ops"] == career_ops


class TestRunEvalNumbering:
    """After a cache eviction reports/ and the batch state are empty, while a
    restored tracker still links every report it ever had. The run must number
    past the tracker, or it mints 001 again (#203). Driven through _run_eval, so
    a call site that passes the wrong path fails here too."""

    class _Stop(Exception):
        pass

    def test_numbers_continue_past_the_tracker(self, tmp_path, monkeypatch):
        career_ops = TestEvalUsesSharedPromptBuilder()._career_ops(tmp_path)
        (career_ops / "data").mkdir()
        (career_ops / "data" / "applications.md").write_text(
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|---|---|---|---|---|---|---|---|\n"
            "| 7 | 2026-01-01 | Acme | Eng | 4.0/5 | Applied | | [3200](reports/3200-acme.md) | |\n",
            encoding="utf-8")
        monkeypatch.setattr(eval_mod, "_check_provider", lambda p: None)
        captured = {}

        def spy(pending, state, report_counter, tracker_counter, co):
            captured.update(report=report_counter, tracker=tracker_counter)
            raise self._Stop()

        monkeypatch.setattr(eval_mod, "assign_job_numbers", spy)
        with pytest.raises(self._Stop):
            eval_mod._run_eval(career_ops, provider="anthropic")
        assert captured == {"report": 3200, "tracker": 7}


class TestUnconformableWarningAtBuildCaller:
    """The 'conforming is on but this model has no known limits' warning is
    emitted where the no-op happens — _build_caller — so every path that builds
    a caller (eval, résumé tailoring, cover letters, article digest) gets it."""

    def _build(self, monkeypatch, capsys, provider, model):
        import pipeline.batch_evaluate as be
        monkeypatch.setenv("GEMINI_FREE_TIER", "true")
        monkeypatch.setattr(be, "_build_single_caller", lambda *a, **k: (lambda *x, **y: "R"))
        monkeypatch.setattr(be, "_build_failover_caller", lambda *a, **k: (lambda *x, **y: "R"))
        be._build_caller(provider, model)
        return capsys.readouterr().err

    def test_warns_for_unknown_gemini_model(self, monkeypatch, capsys):
        assert "will NOT be paced" in self._build(monkeypatch, capsys, "gemini", "gemini-99-new")

    def test_silent_for_known_gemini_model(self, monkeypatch, capsys):
        assert self._build(monkeypatch, capsys, "gemini", "gemini-2.5-flash") == ""

    def test_silent_for_other_providers(self, monkeypatch, capsys):
        # GEMINI_FREE_TIER is global, so a cross-provider tailor split must not
        # be told to look a Claude model up in Google AI Studio.
        assert self._build(monkeypatch, capsys, "anthropic", "claude-sonnet-4-6") == ""

    def test_warns_for_unknown_NON_lead_chain_member(self, monkeypatch, capsys):
        # cap_to_rpd sums across the chain, so a silent unknown member is exactly
        # the unpaced-but-looks-fine case the warning exists for.
        err = self._build(monkeypatch, capsys, "gemini", "gemini-2.5-flash,gemini-99-new")
        assert "gemini-99-new" in err


class TestEnvExampleProviderList:
    """`.env.example` restates the provider names for a person to choose from;
    PROVIDER_DEFAULTS is the list."""

    def test_the_options_line_names_every_provider(self):
        text = (Path(__file__).resolve().parent.parent / ".env.example").read_text(
            encoding="utf-8")
        (line,) = re.findall(r"^# Options: (anthropic\b.+)$", text, re.MULTILINE)
        assert {name.strip() for name in line.split("|")} == set(eval_mod.PROVIDER_DEFAULTS)
