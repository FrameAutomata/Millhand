"""Synchronous parallel batch evaluator supporting multiple LLM providers.

Processes jobs from batch-input.tsv immediately (no async wait) using parallel
workers. Results are written as they complete.

Supported providers
-------------------
  anthropic    claude-haiku-5-5  (default)             ANTHROPIC_API_KEY (+ ANTHROPIC_EFFORT)
  gemini       gemini-2.5-flash  (default)             GEMINI_API_KEY
  openai       gpt-4o-mini       (default)             OPENAI_API_KEY
  groq         llama-3.3-70b-versatile (default)       GROQ_API_KEY
  deepinfra    deepseek-ai/DeepSeek-V4-Flash (def)     DEEPINFRA_API_KEY
  openrouter   meta-llama/llama-3.3-70b-instruct (def) OPENROUTER_API_KEY
  deepseek     deepseek-chat     (default)             DEEPSEEK_API_KEY
  ollama       qwen2.5:32b       (default)             OLLAMA_BASE_URL (default: http://localhost:11434)
  claude-code  claude-opus-5-6   (default)             none: your Claude plan, through the
                                                       `claude` CLI (pipeline/cli_caller.py);
                                                       local only, never auto-detected

Hosted open-model providers (deepinfra, openrouter) serve open-weight models
like Llama 3.3 70B and DeepSeek V3 over OpenAI-compatible APIs. See
QUICKSTART.md "Which provider should I pick?" for guidance on choosing
between providers based on use case.

Escape hatch: set OPENAI_BASE_URL to point the `openai` provider at any
OpenAI-compatible endpoint (e.g. local vLLM server, internal proxy, a
provider we haven't enumerated above). Use BATCH_PROVIDER=openai +
OPENAI_API_KEY=<their-key> + OPENAI_BASE_URL=<their-url>.

DeepSeek's own API (DEEPSEEK_API_KEY, https://api.deepseek.com) is a first-class
provider — cheaper than DeepInfra hosting the same weights, for high-volume runs.

Provider auto-detection: BATCH_PROVIDER env var, then first key found in the
order: gemini → groq → deepinfra → openrouter → deepseek → openai → anthropic.

Requirements (install only the provider you need):
  pip install anthropic                  # anthropic
  pip install google-genai               # gemini (NOT the deprecated google-generativeai)
  pip install openai                     # openai / groq / deepinfra / openrouter / ollama
"""

import argparse
import importlib.util
import json
import os
import random
import signal
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, NamedTuple

from pipeline._batch_common import (
    ABANDONED,
    BATCH_API_STATE,
    COMPLETE_STOPS,
    JOB_SHAPED_STOPS,
    MAX_TOKENS,
    IncompleteResponse,
    PlanLimitReached,
    _clip,
    acquire_process_lock,
    assign_job_numbers,
    atomic_write_text,
    build_user_message,
    env_float,
    eval_system_prompt,
    has_pending_tracker_additions,
    load_pending,
    load_state,
    max_report_num,
    max_tracker_num,
    pid_alive,
    read_process_lock,
    refresh_process_lock,
    release_process_lock,
    read_text,
    run_merge_tracker,
    write_job_result,
)
from pipeline import cli_caller, gemini_limits
from pipeline.agent_cli import HEADLESS_PROVIDERS, cli_available
from pipeline.stdio import line_buffer_stdout

# Hoisted to _batch_common (shared with the UI's local-run orphan guard); kept
# under the old private name for callers/tests that import it from here.
_pid_alive = pid_alive

ROOT = Path(__file__).resolve().parent.parent

PROVIDER_DEFAULTS: dict[str, str] = {
    # Haiku 5.5, not Sonnet: on Artificial Analysis' index (Nov 2026) it
    # outscores every free or low-cost model here at well under a cent an
    # evaluation, and Sonnet 5.5 — 20x the price per token — overtakes it only
    # at high effort or above, where its thinking is billed at that price too.
    "anthropic": "claude-haiku-5-5",
    # gemini-2.5-flash, NOT gemini-2.0-flash: the 2.0 model was deprecated by
    # Google (shutdown 2026-06-01) and its free-tier quota collapsed months
    # ahead of that. 2.5-flash is supported — but its free-tier RPD is only
    # ~20/day, so users running >20 evaluations per day should override
    # BATCH_MODEL to gemma-4-26b-a4b-it (14.4K RPD, but 16K TPM — which is what
    # actually binds, at ~2.4K evaluations/day). See gemini_limits.py for the
    # per-model free-tier caps + the run-time warning, and .env.example.
    "gemini": "gemini-2.5-flash",
    "openai": "gpt-4o-mini",
    "groq": "llama-3.3-70b-versatile",
    # Hosted open-weight providers. The model ID conventions differ across
    # providers (capital vs lowercase namespaces), so these aren't typos.
    # Override via BATCH_MODEL.
    "deepinfra": "deepseek-ai/DeepSeek-V4-Flash",
    "openrouter": "meta-llama/llama-3.3-70b-instruct",
    # DeepSeek's own API (cheaper than DeepInfra hosting the same weights).
    # "deepseek-chat" is the stable flagship alias; override via BATCH_MODEL for a
    # specific version (e.g. DeepSeek-V4-Pro).
    "deepseek": "deepseek-chat",
    "ollama": "qwen2.5:32b",
    # An agent CLI on the person's own plan, no API key (#299). Opus, because
    # it is for the few roles worth a stronger model; for bulk evaluation set
    # BATCH_MODEL=claude-sonnet-5-6, which spends far less of the plan.
    "claude-code": "claude-opus-5-6",
}

# OpenAI-compatible chat base URLs for the providers that use a fixed host.
# (openai uses OPENAI_BASE_URL or the SDK default; ollama uses OLLAMA_BASE_URL.)
# Shared so pipeline/verify_models derives each catalog endpoint from the same
# source instead of re-hardcoding it (one place to update on a host migration).
PROVIDER_BASE_URLS: dict[str, str] = {
    "groq": "https://api.groq.com/openai/v1",
    "deepinfra": "https://api.deepinfra.com/v1/openai",
    "openrouter": "https://openrouter.ai/api/v1",
    "deepseek": "https://api.deepseek.com",
}


# ── Provider client factories ────────────────────────────────────────────────
# Each factory builds the SDK client once and returns a `(system, user) -> str`
# callable. Workers reuse the same client across all jobs.

Caller = Callable[[str, str], str]


# ── Rate-limit retry ────────────────────────────────────────────────────────
# Free tiers (especially Gemini's 15 RPM / 1500 RPD) throttle aggressively
# when the pipeline runs against hundreds of jobs. Without retry, a single
# 429 marks a job permanently failed and we lose evaluations to transient
# throttling. The helpers below wrap each call with exponential backoff so
# rate-limit hiccups self-heal.

# Substrings that consistently appear in rate-limit error messages across
# the providers we support (Anthropic, OpenAI, Groq, Gemini, Ollama-via-
# OpenAI). Match against the lowercased str(exc) so we don't need to import
# every SDK's exception classes (and create hard import-time dependencies on
# providers the user hasn't installed).
_RATE_LIMIT_MARKERS = (
    "rate limit",
    "rate_limit",
    "ratelimit",
    "429",
    "quota",
    "resourceexhausted",
    "resource_exhausted",
    "too many requests",
)

# Server-side trouble that is NOT the caller's fault: worth retrying in place
# and worth failing over to a sibling model. (A live run hit a deepinfra model
# endpoint returning HTTP 500 "inference error" for every request — only
# rate-limits triggered failover, so 183 jobs failed against a configured
# 3-model chain.) Distinct from 4xx caller errors (bad model id, auth), which
# must keep raising immediately.
#
# NB: a bare "connection error" is deliberately NOT here — openai's
# APIConnectionError stringifies to exactly that for a DEAD endpoint (wrong
# OLLAMA_BASE_URL/port), which is a config error that must fail loudly, not
# retry the full backoff x chain for every job (see _CONFIG_ERROR_MARKERS).
# Genuine mid-run network blips (reset/aborted) stay transient.
_TRANSIENT_SERVER_MARKERS = (
    "inference error",
    "internal server error",
    "service unavailable",
    "bad gateway",
    "overloaded",
    "timed out",
    "timeout",
    # A bare "connection error" (openai's APIConnectionError) is a transient
    # blip by default — a dead host/port is caught FIRST by _CONFIG_ERROR_MARKERS
    # (checked against __cause__), so this only retries genuine disconnects.
    "connection error",
    "connection reset",
    "connection aborted",
    "server disconnected",
    "temporarily unavailable",
    # Our own callers raise "<provider> returned empty content" when a model
    # answers 200 with an empty body — a degraded endpoint, or a reasoning
    # model that burned its whole token budget thinking — and for an answer
    # its provider says it cut off or withheld (IncompleteResponse keeps this
    # wording; see _is_countable_failure). Either way the model is unusable for
    # this call: retry, and above all FAIL OVER to a sibling.
    "empty content",
)

# Definitive misconfiguration: a dead host/port or unresolvable name. Retrying
# these for every job just burns ~31s x chain-width x backlog on an error that
# won't self-heal — fail on job 1 instead. openai's APIConnectionError prints a
# bare "Connection error." but carries the real cause ("All connection attempts
# failed" / "Connection refused") on __cause__, so we match against both.
_CONFIG_ERROR_MARKERS = (
    "connection refused",
    "all connection attempts failed",
    "failed to establish a new connection",
    "nodename nor servname",
    "name or service not known",
    "getaddrinfo failed",
    "no address associated with hostname",
)

# An empty-content failure is deterministic on a single model (a reasoning model
# exhausting MAX_TOKENS, a safety block) — failover to a SIBLING is the right
# move, but re-running the identical prompt against the SAME model many times is
# near-pure waste (each is a full-length generation). Cap the in-place retries.
_EMPTY_CONTENT_MAX_ATTEMPTS = 2


def _is_rate_limit_error(exc: BaseException) -> bool:
    """Best-effort detection of provider rate-limit errors.

    Checks numeric status_code/code attributes first (most reliable when the
    SDK exposes them), then falls back to substring matching against the
    error message."""
    if _error_status(exc) == 429:
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _RATE_LIMIT_MARKERS)


def _llm_timeout(default: float = 180.0) -> float:
    """Per-request timeout in seconds (LLM_TIMEOUT env, else `default`). The
    180 an API gets is long enough for a reasoning model writing a full
    evaluation, short enough that a dead endpoint fails over instead of
    freezing a worker; an agent CLI gets cli_caller.DEFAULT_TIMEOUT."""
    return env_float("LLM_TIMEOUT", default)


def _llm_job_budget() -> float:
    """Per-job wall-clock budget in seconds (LLM_JOB_BUDGET env, default 600).
    Bounds how long _call_with_retry keeps STARTING new attempts: once the next
    backoff would cross the deadline it gives up. It cannot interrupt a call
    already in flight, so the true worst case is budget + one more caller
    invocation (a failover chain = chain-width x per-call timeout). Still far
    better than the un-budgeted 6 attempts x chain-width x timeout."""
    return env_float("LLM_JOB_BUDGET", 600.0)


def _is_empty_content_error(exc: BaseException) -> bool:
    return "empty content" in str(exc).lower()


def _error_status(exc: BaseException) -> int | None:
    """The HTTP status an SDK's exception (or our own) carries, else None."""
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _is_transient_provider_error(exc: BaseException) -> bool:
    """Rate limits PLUS server-side failures (5xx, timeouts, 'inference
    error'): everything where a retry or a failover to a sibling model makes
    sense. Definitive caller/config errors (401 auth, 404 bad model id, a dead
    host/port) stay non-transient so a misconfiguration fails loudly on job 1
    instead of burning the whole chain x backlog."""
    # By type and first: a plan limit's own words ("limit", a 429 inside them)
    # would read below as a rate limit worth waiting out.
    if isinstance(exc, PlanLimitReached):
        return False
    # Combine the message with its __cause__ — openai's APIConnectionError
    # stringifies to a bare "Connection error." and puts the real reason
    # ("All connection attempts failed") on the cause.
    text = (str(exc) + " " + str(getattr(exc, "__cause__", "") or "")).lower()
    if any(marker in text for marker in _CONFIG_ERROR_MARKERS):
        return False
    if _is_rate_limit_error(exc):
        return True
    code = _error_status(exc)
    if code is not None:
        if code in (408, 429):     # request timeout / too many requests — transient
            return True
        if 400 <= code < 500:      # other 4xx is the caller's fault — never retry
            return False
        if 500 <= code <= 599:
            return True
    return any(marker in text for marker in _TRANSIENT_SERVER_MARKERS)


# ── Per-job failure allowance (#206) ────────────────────────────────────────
# A failed job is re-queued by the next run, which is right for a 429, a 5xx or
# a timeout — they clear on their own. An answer the model cut off or refused
# does not: it fails the same way on the same JD every day, and every run pays
# the whole in-run retry allowance above for it again. So a job may fail that
# way on MAX_ATTEMPTS runs; then it is `abandoned`, keeps its last error, and
# stays out of the queue until --retry-abandoned. Counted in RUNS — the in-run
# retries are one attempt — and deliberately not an env knob.
MAX_ATTEMPTS = 3

# The failures that count are exactly the IncompleteResponse raised at one of
# two places: a caller that knows why an answer ended (cut off, refused), and
# write_job_result for an answer missing a tag, whatever the provider (#204).
# Not the complement of
# _is_transient_provider_error: "empty content" is transient THERE (retry once,
# fail over to a sibling model) and stays so — IncompleteResponse keeps that
# wording — while a bare empty answer that ended naturally (a degraded endpoint
# answering 200 with nothing), rate limits, server errors and config errors
# count for nothing; the last because they hit every job, and an expired key
# must not use up the backlog's allowance. A type rather than message text, so
# rewording an error cannot silently stop the cap from firing.
def _is_countable_failure(exc: BaseException) -> bool:
    """Whether a job's failure counts against its MAX_ATTEMPTS allowance. The
    cause chain too: a failover chain whose lead was cut off and whose sibling
    was then overloaded raises the overload, caused by the cut-off."""
    while exc is not None:
        if isinstance(exc, IncompleteResponse):
            return True
        exc = exc.__cause__
    return False


def _call_with_retry(
    caller: Caller,
    system: str,
    user: str,
    *,
    max_attempts: int = 6,
    base_delay: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    budget: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> str:
    """Invoke `caller(system, user)` with exponential backoff on transient
    provider errors (rate limits, 5xx/'inference error', timeouts). Caller
    errors (auth, bad model id, a dead host/port) raise immediately — no retry.

    Two bounds keep a provider outage from freezing a worker for tens of
    minutes (`caller` may itself be a multi-model failover chain, so a naive
    `max_attempts x chain-width x per-call timeout` is the worst case):

      * `budget` — a per-job wall-clock deadline (default `_llm_job_budget()`):
        once the next backoff sleep would cross it, give up now.
      * empty-content is capped at `_EMPTY_CONTENT_MAX_ATTEMPTS` in place — it's
        deterministic per model, so re-running the same prompt is near-pure
        waste (the failover to a sibling already happened inside `caller`).

    Backoff: 1, 2, 4, 8, 16 seconds, each with up to 0.5s of random jitter to
    avoid thundering-herd when multiple workers throttle simultaneously.

    The budget is about the PROVIDER's time. A paced `caller` may first sleep
    for minutes on our own token budget (gemini_limits.paced_caller), and that
    queue wait is credited back to the deadline (#148) — otherwise a worker that
    spent its budget queuing met a transient 429 with a retry loop that gave up
    on attempt 1, exactly where the soft token estimate relies on the backoff.

    `sleep`/`monotonic` are parameterized so tests don't have to actually wait."""
    if budget is None:
        budget = _llm_job_budget()
    deadline = monotonic() + budget
    delay = base_delay
    empty_attempts = 0
    gemini_limits.take_pacer_wait()          # this job's credit starts at zero
    for attempt in range(1, max_attempts + 1):
        try:
            return caller(system, user)
        except Exception as exc:
            deadline += gemini_limits.take_pacer_wait()   # queued on OUR budget, not the provider's
            if not _is_transient_provider_error(exc) or attempt == max_attempts:
                raise
            if _is_empty_content_error(exc):
                empty_attempts += 1
                if empty_attempts >= _EMPTY_CONTENT_MAX_ATTEMPTS:
                    raise
            jittered = delay + random.uniform(0, 0.5)
            if monotonic() + jittered >= deadline:
                raise  # the next wait would blow the per-job budget
            print(f"  provider busy (attempt {attempt}/{max_attempts}): "
                  f"sleeping {jittered:.1f}s — {exc}")
            sleep(jittered)
            delay *= 2
    # Unreachable: the for-loop above either returns or raises on the last attempt.
    raise RuntimeError("retry loop exited without return or raise")  # pragma: no cover


# Current Claude models think before they answer, and thinking counts toward
# max_tokens, so the visible-output budget every other provider gets
# (MAX_TOKENS) is too small: measured on real evaluations (2026-11), Haiku 5.5
# at high effort wrote up to 13.4K tokens, thinking plus a ~5K-token report.
# The ceiling is set by the call not being streamed: at the measured ~220
# tokens/s (Haiku 5.5) and ~145 (Sonnet 5.5), 20K finishes well inside
# LLM_TIMEOUT's 180s on both, so a runaway ends as a max_tokens stop (empty
# content: retried at most once) rather than a timeout (retried until the job
# budget runs out). A slower model (Opus, Fable) needs LLM_TIMEOUT raised to
# match, since a non-streamed answer arrives all at once or not at all.
ANTHROPIC_MAX_TOKENS = 20_000

# `output_config.effort`: how much the model thinks. Thinking is billed as
# output, so this is the main cost control on Claude; unset is the model's own
# default. `xhigh` and `max` are left out on purpose — their thinking outruns
# the non-streamed ceiling above, so every job would pay for two cut-off
# attempts and fail.
ANTHROPIC_EFFORT_ENV = "ANTHROPIC_EFFORT"
ANTHROPIC_EFFORTS = ("low", "medium", "high")
_warned_efforts: set[str] = set()

# The Gemini and OpenAI-compatible callers' JOB_SHAPED_STOPS (#204): only these
# reasons raise IncompleteResponse, in the empty-content wording (see
# COMPLETE_STOPS in _batch_common). Unlike COMPLETE_STOPS, an unlisted or missing reason
# is accepted: these backends are many and their vocabularies grow, so an
# unlisted reason is far likelier a dialect of "stop" than a cut, and the
# writer still rejects an answer that lost a tag.
_GEMINI_CUT_FINISHES = frozenset({"MAX_TOKENS", "SAFETY", "RECITATION", "BLOCKLIST",
                                  "PROHIBITED_CONTENT", "SPII", "LANGUAGE"})
_OPENAI_CUT_FINISHES = frozenset({"length", "content_filter"})


def _reason_name(value) -> str:
    """A finish or block reason as its bare name, whether the SDK hands back an
    enum (google-genai's `FinishReason.MAX_TOKENS`) or a string ("length")."""
    return str(getattr(value, "name", value) or "")


def _anthropic_effort() -> str | None:
    """ANTHROPIC_EFFORT, or None for the model's default. An unknown value warns
    once per process and falls back to the default rather than 400-ing every
    job of the run."""
    raw = os.environ.get(ANTHROPIC_EFFORT_ENV, "")
    effort = raw.strip().lower()
    if not effort or effort in ANTHROPIC_EFFORTS:
        return effort or None
    if effort not in _warned_efforts:
        _warned_efforts.add(effort)
        print(f"[config] ignoring invalid {ANTHROPIC_EFFORT_ENV}={raw!r} "
              f"(using the model's default; choose {', '.join(ANTHROPIC_EFFORTS)})")
    return None


def _build_anthropic_caller(model: str) -> Caller:
    import anthropic as _a
    # Same hardening as the openai-compat client: an explicit timeout (the SDK
    # default is 600s) and max_retries=0 so OUR retry/failover layer owns
    # recovery instead of the SDK silently multiplying every wait by its
    # built-in 2 retries.
    client = _a.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"],
                          timeout=_llm_timeout(), max_retries=0)
    effort = _anthropic_effort()
    # Through extra_body rather than the typed `output_config=` keyword: setup
    # never upgrades an existing venv and requirements.txt leaves anthropic
    # unpinned, so on an SDK that predates the keyword every call would raise
    # TypeError. The request body is the same either way.
    extra = {"extra_body": {"output_config": {"effort": effort}}} if effort else {}

    def call(system: str, user: str) -> str:
        msg = client.messages.create(
            model=model,
            max_tokens=ANTHROPIC_MAX_TOKENS,
            # The system prompt is the candidate profile — identical for every
            # job in a run — so it is cached and each later job reads it at a
            # tenth of the input price. A prompt under the model's cacheable
            # minimum is simply not cached; nothing errors.
            system=[{"type": "text", "text": system,
                     "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            **extra,
        )
        # The answer is the TEXT blocks. A thinking model usually leads with a
        # thinking block, which has no .text, so reading content[0] crashed
        # whenever the model thought first.
        text = "".join(b.text for b in msg.content if b.type == "text")
        if msg.stop_reason in JOB_SHAPED_STOPS:
            # Cut off or refused: the job's failure, counted against it (#206).
            raise IncompleteResponse(
                f"anthropic returned empty content (stop_reason={msg.stop_reason})")
        if not text or msg.stop_reason not in COMPLETE_STOPS:
            # An unknown reason is not assumed to be the JD's: failed, not counted.
            raise RuntimeError(
                f"anthropic returned empty content (stop_reason={msg.stop_reason})")
        return text

    return call


def _build_gemini_caller(model: str) -> Caller:
    # Uses the modern `google-genai` SDK (package: google-genai). The older
    # `google-generativeai` package was deprecated in early 2026 — it still
    # works but logs a FutureWarning and won't get bug fixes.
    from google import genai  # type: ignore[import]
    from google.genai import types  # type: ignore[import]
    # http_options.timeout is in MILLISECONDS. Without it the client has no
    # request timeout, so a hung endpoint blocks the worker forever and our
    # retry/failover never gets a chance to fire (LLM_TIMEOUT silently ignored).
    client = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        http_options=types.HttpOptions(timeout=int(_llm_timeout() * 1000)),
    )

    def call(system: str, user: str) -> str:
        resp = client.models.generate_content(
            model=model,
            contents=user,
            config=types.GenerateContentConfig(system_instruction=system),
        )
        # A blocked prompt has no candidate at all: the prompt is what failed.
        blocked = _reason_name(getattr(getattr(resp, "prompt_feedback", None),
                                       "block_reason", None))
        if blocked and blocked.upper() != "BLOCKED_REASON_UNSPECIFIED":
            raise IncompleteResponse(f"gemini returned empty content (block_reason={blocked})")
        candidates = getattr(resp, "candidates", None) or []
        finish = _reason_name(getattr(candidates[0], "finish_reason", None)) if candidates else ""
        if finish.upper() in _GEMINI_CUT_FINISHES:
            raise IncompleteResponse(f"gemini returned empty content (finish_reason={finish})")
        text = getattr(resp, "text", None)
        if not text:
            raise RuntimeError("gemini returned empty content")
        return text

    return call


# Providers whose OpenAI-compatible backends are vLLM/TGI-style and accept
# `chat_template_kwargs` — so we can turn off a reasoning model's <think> phase.
# Real OpenAI / Groq reject unknown body params, so they never get the toggle.
_THINKING_TOGGLE_PROVIDERS = frozenset({"deepinfra", "openrouter", "ollama"})


def _build_openai_compat_caller(model: str, api_key: str, base_url: str | None = None,
                                disable_thinking: bool = False) -> Caller:
    from openai import OpenAI  # type: ignore[import]
    # Explicit timeout: the SDK default is 600s, so a hung endpoint silently
    # stalls a worker for 10 minutes per attempt (a live MiMo outage froze a
    # 16-worker run for hours with zero output). max_retries=0 because OUR
    # retry/failover layer owns recovery — the SDK's hidden 2 retries
    # multiplied every wait.
    client = OpenAI(api_key=api_key, base_url=base_url,
                    timeout=_llm_timeout(), max_retries=0)
    # Reasoning models (MiMo, Qwen3, DeepSeek-R1) emit long <think> traces by
    # default — slow, and they can exhaust max_tokens before producing the answer
    # (→ empty content). For short/direct outputs we don't need it, so pass
    # chat_template_kwargs to disable it. Non-reasoning models ignore the field.
    extra_body = {"chat_template_kwargs": {"enable_thinking": False}} if disable_thinking else None

    def call(system: str, user: str) -> str:
        resp = client.chat.completions.create(
            model=model,
            max_tokens=MAX_TOKENS,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            extra_body=extra_body,
        )
        choice = resp.choices[0]
        finish = _reason_name(getattr(choice, "finish_reason", None))
        if finish.lower() in _OPENAI_CUT_FINISHES:
            raise IncompleteResponse(f"provider returned empty content (finish_reason={finish})")
        content = choice.message.content
        if not content:
            # None happens on refusals / tool-only responses. Treat as failure.
            raise RuntimeError("provider returned empty content")
        return content

    return call


def _split_models(model: str) -> list[str]:
    """Parse a model spec into a list. Comma-separated = a failover chain tried
    in order; a single value = no failover (back-compatible)."""
    return [m.strip() for m in (model or "").split(",") if m.strip()]


def _counted(caller: Caller, on_request: Callable[[], None] | None) -> Caller:
    """`caller`, calling `on_request()` as each request goes out. Wrapped
    around one model's caller, inside its pacing and inside a failover chain,
    so a count is of requests sent — a chain's every member, after any wait
    on our own budget — not of calls into the chain."""
    if on_request is None:
        return caller

    def call(system: str, user: str) -> str:
        on_request()
        return caller(system, user)
    return call


def _build_failover_caller(provider: str, models: list[str], *,
                           disable_thinking: bool = False,
                           on_request: Callable[[], None] | None = None) -> Caller:
    """Try each model in order, falling over to the next when one is overloaded
    (429 / "engine_overloaded"). Raises the last overload error if ALL are busy —
    which _call_with_retry then backs off and retries (re-trying the whole chain).
    Non-overload errors (e.g. a bad model id) raise immediately and aren't masked.

    Each member is paced on its OWN limits before it joins the chain (#147), so
    the request that actually goes out is the one that is paced, to the row of
    the model it goes to — and each real attempt is charged to the model that
    served it, rather than N attempts to the lead as one. `paced_caller` is a
    no-op for a model outside the free-tier table."""
    built = [(m, gemini_limits.paced_caller(
                  _counted(_build_single_caller(provider, m, disable_thinking=disable_thinking),
                           on_request), m))
             for m in models]

    def call(system: str, user: str) -> str:
        last_exc: Exception | None = None
        incomplete: IncompleteResponse | None = None
        for i, (model, caller) in enumerate(built):
            try:
                return caller(system, user)
            except Exception as exc:
                if not _is_transient_provider_error(exc):
                    raise
                last_exc = exc
                if isinstance(exc, IncompleteResponse) and incomplete is None:
                    incomplete = exc
                if i + 1 < len(built):
                    print(f"  model unavailable ({model}: {str(exc)[:60]}) — "
                          f"failing over to {built[i + 1][0]}")
        if last_exc is None:
            raise RuntimeError("no models configured")
        # The last member's error decides retry and backoff, as before; a
        # cut-off earlier in the chain is kept as its cause, so the job is
        # still charged for it (#206).
        if incomplete is not None and last_exc is not incomplete:
            raise last_exc from incomplete
        raise last_exc

    return call


def _build_caller(provider: str, model: str, *, disable_thinking: bool = False,
                  on_request: Callable[[], None] | None = None) -> Caller:
    """Build the LLM caller. `model` may be a comma-separated failover chain
    (tried in order on overload). `disable_thinking` is honored per the
    single-model builder. `on_request`, when given, is called as each request
    goes out to the provider (_counted): what a spend line counts."""
    models = _split_models(model)
    # Gemini free-tier conforming: pace each call to the RPM and TPM of the
    # model it goes to. No-op unless GEMINI_FREE_TIER is set and that model is
    # a known free-tier model. Per MEMBER, not on the chain's lead (#147): the
    # documented chain "gemini-2.5-flash,gemma-4-26b-a4b-it" spends flash's 20
    # RPD in its first 20 evaluations and then answers from gemma — 16,000 TPM —
    # which lead-pacing held to flash's 250,000 budget, 15x over, for the rest
    # of the run. So the chain builder paces each member as it builds it.
    if len(models) > 1:
        caller = _build_failover_caller(provider, models, disable_thinking=disable_thinking,
                                        on_request=on_request)
    else:
        only = models[0] if models else model
        caller = gemini_limits.paced_caller(
            _counted(_build_single_caller(provider, only, disable_thinking=disable_thinking),
                     on_request), only)
    # Warn HERE rather than at the eval stage, because this is where the no-op
    # happens: every caller in the repo is built through this function
    # (resume_tailor, cover_letters, article_digest and handoff's --handoff-tailor
    # all reach it via resolve_caller), so warning at one caller's stage left the
    # other four silently unpaced — the same silence, one layer up.
    #
    # Gated on the provider, not just the model name: GEMINI_FREE_TIER is a
    # global flag, so a cross-provider split (evaluate on Gemini, TAILOR_PROVIDER
    # =anthropic) would otherwise reach this with a Claude model and advise
    # looking it up in AI Studio, which has no row for it.
    #
    # Passed the whole SPEC, not `lead`: unknown_members is spec-shaped and
    # cap_to_rpd already sums across the chain, so an unknown non-lead member is
    # exactly the unpaced-but-silent case this exists to end.
    if provider == "gemini":
        unconformable = gemini_limits.format_unconformable_warning(model)
        if unconformable:
            print(unconformable, file=sys.stderr)
    return caller


def _build_single_caller(provider: str, model: str, *, disable_thinking: bool = False) -> Caller:
    """Build a caller bound to one model. `disable_thinking` turns off reasoning
    models' <think> phase, but only for providers whose backend supports the
    toggle (vLLM/TGI-style); ignored elsewhere so callers can pass it safely
    regardless of which provider is active."""
    toggle = disable_thinking and provider in _THINKING_TOGGLE_PROVIDERS
    if provider in HEADLESS_PROVIDERS:
        # Raises cli_caller.CliNotReady, with its own sentence, when the CLI is
        # missing or would bill anything but the plan.
        return cli_caller.build(HEADLESS_PROVIDERS[provider], model,
                                effort=_anthropic_effort(),
                                timeout=_llm_timeout(cli_caller.DEFAULT_TIMEOUT))
    if provider == "anthropic":
        return _build_anthropic_caller(model)
    if provider == "gemini":
        return _build_gemini_caller(model)
    if provider == "openai":
        # OPENAI_BASE_URL escape hatch — lets users point the openai provider
        # at any OpenAI-compatible endpoint (local vLLM, internal proxy, a
        # provider we haven't added explicitly). Empty string handled the same
        # way as unset.
        base_url = os.environ.get("OPENAI_BASE_URL") or None
        return _build_openai_compat_caller(
            model, api_key=os.environ["OPENAI_API_KEY"], base_url=base_url,
        )
    if provider in PROVIDER_BASE_URLS:
        # Hosted OpenAI-compatible providers (groq/deepinfra/deepseek/openrouter):
        # one branch keyed off the shared tables so adding a provider is a
        # table-only change. Passing `toggle` uniformly is safe — it's already
        # gated to _THINKING_TOGGLE_PROVIDERS, so it's False for e.g. groq.
        return _build_openai_compat_caller(
            model, api_key=os.environ[_PROVIDER_KEYS[provider]],
            base_url=PROVIDER_BASE_URLS[provider], disable_thinking=toggle,
        )
    if provider == "ollama":
        # `or DEFAULT` not `get(VAR, DEFAULT)` — see BATCH_MODEL fix below for
        # the rationale. Empty-string OLLAMA_BASE_URL would otherwise produce
        # a bogus "/v1" base URL.
        base = (os.environ.get("OLLAMA_BASE_URL") or "http://localhost:11434").rstrip("/") + "/v1"
        return _build_openai_compat_caller(model, api_key="ollama", base_url=base, disable_thinking=toggle)
    raise ValueError(f"Unknown provider: {provider!r}. Choose: {', '.join(PROVIDER_DEFAULTS)}")


# ── Provider validation ──────────────────────────────────────────────────────

# Detection order matters when a user has multiple keys configured. We check
# free-tier providers first (Gemini, Groq), then hosted open-model providers
# (DeepInfra, OpenRouter), then closed-weights paid APIs (OpenAI, Anthropic).
# Users can always override with BATCH_PROVIDER if they want a specific one.
# ollama has no required key, so it is excluded from auto-detection.
_PROVIDER_KEYS: dict[str, str] = {
    "gemini": "GEMINI_API_KEY",
    "groq": "GROQ_API_KEY",
    "deepinfra": "DEEPINFRA_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
}


# The module each provider's caller imports (`_build_single_caller`): the
# OpenAI-compatible family, ollama included, all go through the `openai` SDK.
# The imports are lazy, inside the builders, so a key with no SDK behind it
# used to read as a working API path everywhere that asked only about the key
# — /api/capabilities among them — and failed with an ImportError at the first
# evaluation. A hosted board's runtime ships without them unless its package
# adds them. `TestProviderSdkModule` holds the keys to PROVIDER_DEFAULTS.
# None for an agent CLI: there is nothing to import, and `_check_provider` asks
# whether the CLI is installed.
PROVIDER_SDK_MODULE: dict[str, str | None] = {
    "anthropic": "anthropic",
    "gemini": "google.genai",
    "openai": "openai",
    "groq": "openai",
    "deepinfra": "openai",
    "openrouter": "openai",
    "deepseek": "openai",
    "ollama": "openai",
    "claude-code": None,
}


def provider_sdk_missing(provider: str) -> str | None:
    """The module `provider`'s caller needs when it cannot be imported, else
    None. Asked of `find_spec`, so the SDK itself is not imported to answer
    (only a dotted name's parent package, `google`). None for a provider this
    does not know: `_build_caller` refuses that with an error naming the
    choices, which says more than a module name would. A dotted name whose
    parent is missing raises rather than returning None (`google` absent for
    `google.genai`), and that is the same answer."""
    module = PROVIDER_SDK_MODULE.get(provider)
    if module is None:
        return None
    try:
        found = importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):     # ModuleNotFoundError is an ImportError
        found = False
    return None if found else module


def _detect_provider() -> str | None:
    explicit = os.environ.get("BATCH_PROVIDER", "").strip().lower()
    if explicit:
        return explicit
    for provider, key in _PROVIDER_KEYS.items():
        if os.environ.get(key):
            return provider
    return None


def _check_provider(provider: str) -> str | None:
    """Why `provider` cannot be used here, or None. Asked on every page load of
    the UI, so it starts no process: an agent CLI's sign-in is checked when its
    caller is built."""
    cli = HEADLESS_PROVIDERS.get(provider)
    if cli and not cli_available(cli):
        return f"`{cli.binary}` is not on PATH, so {provider} cannot be used ({cli.install_hint})"
    key = _PROVIDER_KEYS.get(provider)
    if key and not os.environ.get(key):
        return f"{key} not set"
    return None


def resolve_caller(provider: str | None = None, model: str | None = None, *,
                   lead_env: str | None = None, lead_provider_env: str | None = None,
                   disable_thinking: bool = False,
                   on_request: Callable[[], None] | None = None):
    """Build an LLM caller, resolving provider and model from one place (cover
    letters, resume tailoring, and the article digest all funnel through here
    instead of each re-implementing the precedence chain).

    provider: `lead_provider_env` (e.g. TAILOR_PROVIDER, a deliberate per-caller
        override) if set wins, else the explicit arg, else BATCH_PROVIDER / first
        provider key found. The dedicated env wins over the arg because callers
        thread the EVAL provider in as `provider=`, and a tailor override must
        beat that inherited value, not lose to it.
    model: explicit → `lead_env` override (e.g. COVER_MODEL) → BATCH_MODEL →
        the provider's default. Each may be a comma-separated failover chain.
        Raises a clear error (never a bare KeyError) when the provider is
        unknown/unconfigured.

    lead_provider_env: a provider chosen specifically for THIS caller (TAILOR_PROVIDER
        — evaluate on one provider, tailor on another). When set, the model resolves
        from explicit → lead_env → the provider's default ONLY; BATCH_MODEL is
        skipped, since it names a model for the EVAL provider and would be a
        wrong/invalid id on a different one (e.g. a Gemini model id sent to Anthropic)."""
    provider, model = resolve_provider_model(provider, model, lead_env=lead_env,
                                             lead_provider_env=lead_provider_env)
    return _build_caller(provider, model, disable_thinking=disable_thinking,
                         on_request=on_request)


def resolve_provider_model(provider: str | None = None, model: str | None = None, *,
                           lead_env: str | None = None,
                           lead_provider_env: str | None = None) -> tuple[str, str]:
    """The (provider, model) resolve_caller builds its caller for, by the
    precedence its docstring states — asked apart from building one by a
    caller that has to say what it spent on (an apply kit's spend line), so
    the line cannot name another model than the one paid for. RuntimeError
    when there is no provider, or no model for it."""
    dedicated = (os.environ.get(lead_provider_env, "").strip() if lead_provider_env else "")
    provider = (dedicated or provider or _detect_provider() or "").strip()
    if not provider:
        raise RuntimeError(
            "no LLM provider configured — set a provider key (GEMINI_API_KEY, "
            "DEEPINFRA_API_KEY, ...) or BATCH_PROVIDER in .env"
        )
    lead = os.environ.get(lead_env) if lead_env else None
    chain = ([model, lead, PROVIDER_DEFAULTS.get(provider)] if dedicated else
             [model, lead, os.environ.get("BATCH_MODEL"),
              PROVIDER_DEFAULTS.get(provider)])
    model = next((m for m in chain if m), None)
    if not model:
        raise RuntimeError(f"unknown LLM provider '{provider}' — no default model; "
                           "set BATCH_MODEL or use a known provider")
    return provider, model


# ── Worker ───────────────────────────────────────────────────────────────────

def _without_keys(text: str) -> str:
    """`text` with every provider key this process holds cut out. A job's error
    is kept in the state file and can reach Discord or email through the daily
    digest, where GitHub masks nothing, and a key pasted with a line break
    comes back in the exception whole ("Illegal header value b'…'")."""
    for name in _PROVIDER_KEYS.values():
        for part in os.environ.get(name, "").split():
            if len(part) >= 8:
                text = text.replace(part, "[key]")
    return text


class _JobResult(NamedTuple):
    """What became of one queued job."""
    success: bool
    jid: str
    error: str | None = None
    countable: bool = False      # counts against the job's allowance (#206)
    run_wide: bool = False       # an error every job would meet the same way (#266)
    plan_limit: bool = False     # not evaluated: the plan has no room


def _failed_result(jid: str, exc: BaseException) -> _JobResult:
    """What a job's exception says about the job and about the run: the one
    classification _RunStop reads, for every stage that sends jobs."""
    error = _without_keys(str(exc))
    if isinstance(exc, PlanLimitReached):
        return _JobResult(False, jid, error, plan_limit=True)
    countable = _is_countable_failure(exc)
    # A 413 reads as a rate limit (Groq says so) and is retried as one, but a
    # request too large for the plan is too large every time.
    run_wide = not countable and (not _is_transient_provider_error(exc)
                                  or _error_status(exc) == 413)
    return _JobResult(False, jid, error, countable=countable, run_wide=run_wide)


def _call_attempts(model: str) -> int:
    """How many tries a job gets. A failover chain already tries each sibling
    within one call, so it needs far fewer whole-chain retries than a single
    model, which has no sibling to fall over to."""
    return 3 if len(_split_models(model)) > 1 else 6


def _process_one(
    job_meta: dict,
    system_prompt: str,
    caller: Caller,
    reports_dir: Path,
    tracker_dir: Path,
    today: str,
    state: dict,
    state_lock: threading.Lock,
    *,
    max_attempts: int = 6,
    budget: float | None = None,
) -> _JobResult:
    """Evaluate one job. Whether a failure counts against the job's allowance
    is the exception's type, decided here; whether the RUN lets it count is
    _charge_failed_runs'."""
    jid = job_meta["id"]
    try:
        response = _call_with_retry(
            caller, system_prompt, build_user_message(job_meta, today),
            max_attempts=max_attempts, budget=budget,
        )
        out = write_job_result(response, job_meta, reports_dir, tracker_dir, today)

        with state_lock:
            state["jobs"][jid]["status"] = "completed"
            state["jobs"][jid]["report"] = f"reports/{out['report_file']}"
            if out["summary"].get("score") is not None:
                state["jobs"][jid]["score"] = out["summary"]["score"]

        return _JobResult(True, jid)

    except Exception as exc:
        result = _failed_result(jid, exc)
        # A plan limit is not this job's failure: its entry stays as the run
        # queued it.
        if not result.plan_limit:
            with state_lock:
                state["jobs"][jid]["status"] = "failed"
                state["jobs"][jid]["error"] = result.error
        return result


def _runs_trouble(failures: dict[str, bool], processed: int,
                  previously_failed: set[str]) -> bool:
    """Whether this run's countable failures (`failures`: job id → countable)
    look like the RUN's trouble rather than the jobs': two or more jobs ran, at
    least half of them failed countably, and at least one of those had never
    failed before (`previously_failed`: the jobs whose state said `failed` when
    the run began). Run-wide trouble hits fresh jobs too — an effort setting
    that thinks past the output cap cuts most answers off."""
    countable = [jid for jid, c in failures.items() if c]
    ran = processed + len(failures)
    return (ran >= 2 and 2 * len(countable) >= ran
            and any(jid not in previously_failed for jid in countable))


def _charge_failed_runs(jobs_state: dict, failures: dict[str, bool], processed: int,
                        previously_failed: set[str]) -> list[str]:
    """Count this run's countable failures against each job's allowance; return
    the ids that reached MAX_ATTEMPTS, now `abandoned` with their error kept.

    A run in trouble of its own (`_runs_trouble`) counts for nobody: counting it
    would abandon the whole backlog in MAX_ATTEMPTS days. A queue left with only
    stuck jobs is counted, which "nothing succeeded" alone never did, and one
    success no longer switches the protection off."""
    countable = [jid for jid, c in failures.items() if c]
    if _runs_trouble(failures, processed, previously_failed):
        print(f"[batch-eval] {len(countable)} of {processed + len(failures)} jobs failed the same way, some for the "
              "first time — read as a problem with the run, not the jobs, so no job's "
              "attempt count moved")
        return []
    abandoned = []
    for jid in countable:
        job = jobs_state[jid]
        job["attempts"] = job.get("attempts", 0) + 1
        if job["attempts"] >= MAX_ATTEMPTS:
            job["status"] = ABANDONED
            abandoned.append(jid)
            print(f"  [{jid}] ABANDONED after {MAX_ATTEMPTS} failed runs: "
                  f"{job.get('company') or '?'} — {job.get('error')}")
    return abandoned


RUN_ERROR_MAX = 300


def _error_kind(error: str) -> str:
    """What makes two errors the same one: their words, less any holding a
    digit. A request id, "retry in 41.2s" or a token count makes every copy of
    one error a different string."""
    return " ".join(w for w in error.split() if not any(c.isdigit() for c in w))


# How many jobs must fail the same run-wide way, with nothing evaluated, before
# the run stops sending (#266).
RUN_STOP_AFTER = 3


class _RunStop:
    """Why this run has stopped sending jobs, or "" while it goes on.

    Two things stop it. A plan limit, at once: every later call would be
    refused. And (#266) RUN_STOP_AFTER jobs failing the same run-wide way while
    nothing has succeeded — a bad key or a wrong model, which a queue of 190
    would otherwise meet 190 times. At least one of them must not have failed
    before, `_runs_trouble`'s rule: postings stuck at the head of the queue (too
    long for the model, say) must not stop every run for good.

    Workers record each result as it lands and ask before taking the next job,
    so the stop takes effect without waiting for the main thread."""

    def __init__(self, previously_failed: set[str]) -> None:
        self.reason = ""
        self.plan_limit = False
        self._previously_failed = previously_failed
        self._succeeded = False
        self._kinds: dict[str, list[str]] = defaultdict(list)
        self._lock = threading.Lock()

    def record(self, result: _JobResult) -> None:
        with self._lock:
            if result.success:
                self._succeeded = True
            elif self.reason:
                return
            elif result.plan_limit:
                self.reason, self.plan_limit = result.error, True
            elif result.run_wide and not self._succeeded:
                jids = self._kinds[_error_kind(result.error)]
                jids.append(result.jid)
                if (len(jids) >= RUN_STOP_AFTER
                        and any(j not in self._previously_failed for j in jids)):
                    self.reason = result.error


def _restore_unfinished(jobs_state: dict, earlier_errors: dict) -> None:
    """A job this run did not finish is as it was before it: still failed if it
    had failed, so the next run's run-wide tests do not take it for a fresh
    one."""
    for jid, error in earlier_errors.items():
        job = jobs_state.get(jid)
        if job and job.get("status") == "pending":
            job.update(status="failed", error=error)


def _all_failed(errors: list[str]) -> str:
    """What a run in which no evaluation succeeded says of itself, from every
    job's error: how many there were, and one of the kind most of them are
    (`_error_kind`, or any two identical errors of another kind would win)."""
    kinds = defaultdict(list)
    for error in errors:
        kinds[_error_kind(error)].append(" ".join(error.split()))
    said = max(kinds.values(), key=len)[0]
    return (f"Every evaluation failed ({len(errors)}), most often with: "
            f"{_clip(said, RUN_ERROR_MAX) or 'no error text'}")


# ── Main entry point ─────────────────────────────────────────────────────────

def _eval_lock_max_age() -> float:
    """How long a lock may go un-heartbeated before another run may reclaim it
    (EVAL_LOCK_MAX_AGE env, default 30 min). The holder refreshes its timestamp
    after every job, so a genuine live run never approaches this — it's the
    pid-reuse safety valve, not a run-length cap."""
    return env_float("EVAL_LOCK_MAX_AGE", 1800.0)


@dataclass(frozen=True)
class EvalRun:
    """What `run` reports: how many jobs it evaluated (a dry run: would
    evaluate), and whether the tracker merge it ran — the heal sweep of an
    earlier run's additions, or the merge after evaluating — was clean
    (`run_merge_tracker`'s True). A run that merged nothing is clean: no
    evaluation and no queued addition is not a failure. `failure` is what an
    all-failed run says of itself (`_all_failed`), or one a plan limit stopped
    before it evaluated anything; "" for any other: nothing to evaluate is not
    one, nor is a run where some succeeded, nor a quiet day whose only jobs are
    ones the model refuses or cuts off, since that is the jobs' trouble and is
    counted against them.

    orchestrate turns `merge_clean=False` and `failure` into its exit code
    after every later stage has run, which is what fails the cloud daily's
    evaluate step — there the queue is not cached, so a refused addition is not
    retried, and the digest's failure notice is what reaches the person."""
    processed: int
    merge_clean: bool = True
    failure: str = ""


def run(
    career_ops: Path,
    provider: str | None = None,
    model: str | None = None,
    concurrency: int = 3,
    dry_run: bool = False,
    retry_abandoned: bool = False,
) -> EvalRun:
    """Evaluate pending jobs synchronously, then merge (see `EvalRun`).

    `retry_abandoned` puts every abandoned job back in the queue with a fresh
    allowance of MAX_ATTEMPTS failed runs.

    Single-flight across processes: two concurrent evaluations (e.g. a
    forgotten background run plus a fresh one — a live incident) contend on the
    same state file and double-hit the provider. The shared atomic pid+timestamp
    lock refuses the second run loudly; a lock whose pid is dead (crash, os._exit
    on Ctrl-C) or whose heartbeat went stale is reclaimed automatically."""
    lock_path = Path(career_ops) / "batch" / ".eval-lock"
    if not acquire_process_lock(lock_path, max_age=_eval_lock_max_age()):
        pid, _ = read_process_lock(lock_path)
        print(f"[batch-eval] REFUSED: another evaluation (pid {pid}) is already "
              "running — wait for it to finish or kill it first (concurrent runs "
              "corrupt shared state). Nothing was evaluated this run.",
              file=sys.stderr)
        return EvalRun(0)
    try:
        return _run_eval(career_ops, provider, model, concurrency, dry_run,
                         retry_abandoned=retry_abandoned)
    finally:
        # Releases only if we still own it (release_process_lock guards against
        # deleting a lock a stale-takeover handed to another process).
        release_process_lock(lock_path)


def _run_eval(
    career_ops: Path,
    provider: str | None = None,
    model: str | None = None,
    concurrency: int = 3,
    dry_run: bool = False,
    *,
    retry_abandoned: bool = False,
) -> EvalRun:
    provider = (provider or _detect_provider() or "").strip().lower()
    if not provider:
        print(
            "error: no LLM provider configured. Set BATCH_PROVIDER or one of: "
            "GEMINI_API_KEY, GROQ_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY, "
            "or OLLAMA_BASE_URL with BATCH_PROVIDER=ollama",
            file=sys.stderr,
        )
        return EvalRun(0)

    if provider not in PROVIDER_DEFAULTS:
        print(f"error: unknown provider {provider!r}. Choose: {', '.join(PROVIDER_DEFAULTS)}", file=sys.stderr)
        return EvalRun(0)

    # Note: `os.environ.get("BATCH_MODEL", DEFAULT)` would NOT fall back to
    # DEFAULT when the env var is set to an empty string — and that's exactly
    # what the GHA workflow does when `vars.BATCH_MODEL` isn't configured
    # (`BATCH_MODEL: ${{ vars.BATCH_MODEL || '' }}` injects ""). The empty
    # string then propagated to the Gemini SDK and produced
    # `GenerateContentRequest.model: unexpected model name format`. Treat
    # both unset and empty-string as "use the per-provider default".
    model = model or os.environ.get("BATCH_MODEL") or PROVIDER_DEFAULTS[provider]
    today = datetime.now().strftime("%Y-%m-%d")

    batch_input = career_ops / "batch" / "batch-input.tsv"
    state_path = career_ops / BATCH_API_STATE
    reports_dir = career_ops / "reports"
    tracker_dir = career_ops / "batch" / "tracker-additions"
    applications_md = career_ops / "data" / "applications.md"

    if not batch_input.exists():
        print("[batch-eval] no batch-input.tsv found — nothing to evaluate")
        return EvalRun(0)

    state = load_state(state_path)
    if retry_abandoned:
        # Back to `failed` with a fresh allowance, keeping the error. Written
        # with the run's state, so a revived job the free-tier cap defers keeps
        # the fresh allowance for the run that does reach it.
        revived = 0
        for job in state.get("jobs", {}).values():
            if job.get("status") == ABANDONED:
                job["status"], job["attempts"] = "failed", 0
                revived += 1
        if revived and not dry_run:
            # Saved now: an early return below (no provider key, no CV, nothing
            # pending) must not leave the line below claiming something it isn't.
            atomic_write_text(state_path, json.dumps(state, indent=2, ensure_ascii=False))
        print(f"[batch-eval] --retry-abandoned: {revived} abandoned job(s) back in the queue"
              + (" (dry run: not saved)" if dry_run and revived else ""))
    pending = load_pending(batch_input, state)

    if not pending:
        print("[batch-eval] all jobs already evaluated — nothing to do")
        # A previous run may have been interrupted (Ctrl-C os._exit / UI cancel)
        # after writing reports + tracker TSVs but BEFORE merging. With zero
        # pending we'd otherwise skip the merge forever, leaving those
        # evaluations invisible in applications.md until some future run happens
        # to process ≥1 new job. Heal it here — merge-tracker moves merged TSVs
        # out, so this is a no-op once they're folded in.
        if not dry_run and has_pending_tracker_additions(tracker_dir):
            return EvalRun(0, merge_clean=run_merge_tracker(career_ops))
        return EvalRun(0)

    # ThreadPoolExecutor(max_workers=0) raises ValueError; a typo'd
    # BATCH_CONCURRENCY ("0", "0.9"→0) shouldn't traceback the eval stage after
    # scrape/filter/screen/bridge already did the expensive work.
    concurrency = max(1, int(concurrency))

    if provider in HEADLESS_PROVIDERS:
        # More workers would only queue on the caller's own limit.
        concurrency = min(concurrency, cli_caller.MAX_CONCURRENT)

    # Gemini free tier: when conforming (GEMINI_FREE_TIER), cap the run to the
    # model's daily RPD and defer the rest to the next run; otherwise just warn.
    # (Per-minute RPM *and* per-minute TPM pacing happen inside the caller — see
    # _build_caller.)
    #
    # The warning comes first and prints whether or not the cap fires, because
    # the two lines answer different questions: the warning is what the model can
    # get through in a day (which its RPD overstates whenever TPM binds), the cap
    # line is what this run will attempt. Under the old if/else the capped case —
    # the biggest queue, the one most in need of the number — was the one case
    # that never heard it.
    total = len(pending)
    warning = gemini_limits.format_free_tier_warning(model, total)
    if warning:
        print(warning, file=sys.stderr)
    pending, deferred = gemini_limits.cap_to_rpd(pending, model)
    if deferred:
        print(f"[batch-eval] free-tier cap: evaluating {len(pending)} of {total} today; "
              f"{deferred} deferred to the next run.", file=sys.stderr)

    # The "conforming is on but this model's limits are unknown" warning is not
    # printed here — _build_caller emits it, so every caller-building path gets
    # it rather than just this stage.

    print(f"[batch-eval] {len(pending)} job(s) | provider={provider} | model={model} | workers={concurrency}")

    if dry_run:
        for row in pending[:5]:
            print(f"  [{row['id']}] {row.get('source') or '?'} / {row.get('notes') or '?'}")
        if len(pending) > 5:
            print(f"  ... and {len(pending) - 5} more")
        return EvalRun(len(pending))

    err = _check_provider(provider)
    if err:
        print(f"error: {err}", file=sys.stderr)
        # A missing CLI is red like a CLI that is signed out (below).
        return EvalRun(0, failure=err if provider in HEADLESS_PROVIDERS else "")

    cv = read_text(career_ops / "cv.md")
    if not cv:
        print("error: career-ops/cv.md not found — cannot evaluate without a CV", file=sys.stderr)
        return EvalRun(0)

    # cv.md above is still the "profile configured" sentinel (a PROFILE.md-only
    # setup is a later-commit concern). eval_system_prompt is the shared builder:
    # it uses the living PROFILE.md when present, else the seed files — the same
    # resolution the UI add-job path uses, so the two never diverge.
    system_prompt = eval_system_prompt(career_ops)

    report_counter = max_report_num(reports_dir, state, applications_md)
    tracker_counter = max_tracker_num(applications_md, state)

    reports_dir.mkdir(parents=True, exist_ok=True)
    tracker_dir.mkdir(parents=True, exist_ok=True)

    # Before assign_job_numbers rebuilds the entries: which jobs had failed
    # before this run (and with what), for the run-wide tests and for any this
    # run queues and never sends.
    earlier_errors = {jid: j.get("error", "") for jid, j in state.get("jobs", {}).items()
                      if j.get("status") == "failed"}
    previously_failed = set(earlier_errors)
    jobs = assign_job_numbers(pending, state, report_counter, tracker_counter, career_ops)

    state["provider"] = provider
    state["model"] = model
    state["status"] = "in_progress"

    try:
        caller = _build_caller(provider, model)
    except cli_caller.CliNotReady as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EvalRun(0, failure=str(exc))
    call_attempts = _call_attempts(model)
    job_budget = _llm_job_budget()

    # Re-entrant: the interrupt handler takes it, and may land on the main
    # thread while that thread is flushing state under it.
    state_lock = threading.RLock()
    processed = 0
    failures: dict[str, bool] = {}     # job id -> countable
    not_run: list[str] = []            # queued, never evaluated: the run stopped
    stop = _RunStop(previously_failed)
    interrupted = {"flag": False}

    def _attempt(meta: dict) -> _JobResult | None:
        """One queued job, or None when the run has stopped since it was queued."""
        if stop.reason:
            return None
        result = _process_one(
            meta, system_prompt, caller, reports_dir, tracker_dir, today,
            state, state_lock, max_attempts=call_attempts, budget=job_budget,
        )
        stop.record(result)
        return result

    def _save_and_exit(*_a) -> None:
        # Re-entrant: a SECOND Ctrl-C while we're still saving goes straight to a
        # hard exit, instead of falling back into the blocking thread-join that
        # froze the old code. State was persisted after every finished job and
        # unfinished jobs stay pending, so a hard exit loses nothing.
        if interrupted["flag"]:
            cli_caller.stop_all()
            os._exit(130)
        interrupted["flag"] = True
        try:
            with state_lock:
                # Charged on the way out too, or a run cut short every time (a
                # timeout, a cancel) never moves a stuck job's count.
                _restore_unfinished(state["jobs"], earlier_errors)
                _charge_failed_runs(state["jobs"], failures, processed, previously_failed)
                atomic_write_text(state_path, json.dumps(state, indent=2, ensure_ascii=False))
        finally:
            # An agent CLI call is a child of ours in a session of its own, so
            # nothing else stops it. After the save: a call killed here must
            # not be recorded as that job's failure.
            cli_caller.stop_all()
        print(f"\n[batch-eval] interrupted — {processed} processed, {len(failures)} failed; "
              "remaining jobs stay pending for the next run.")
        # os._exit skips stdio flushing and atexit entirely, so this is the one
        # place a print needs an explicit push: line_buffer_stdout() swallows
        # its own failure by design, and if the reconfigure didn't take (a
        # supervisor or embedding host replacing sys.stdout) the buffered
        # summary would simply be discarded. Every other retired flush=True
        # degraded to "shows up later"; this one degraded to "never".
        sys.stdout.flush()
        os._exit(130)

    # Install a handler so a second Ctrl-C re-enters cleanly, and so SIGTERM
    # (the UI's Cancel) saves the same way. Only works from the main thread; if
    # we're not on it (ValueError), the timed-wait loop below still catches
    # KeyboardInterrupt.
    old_handlers = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            old_handlers[signum] = signal.signal(signum, _save_and_exit)
        except (ValueError, OSError):
            pass

    lock_path = career_ops / "batch" / ".eval-lock"
    # Heartbeat the lock often enough that even a single slow job (up to the
    # per-job budget) can't let it look stale to a would-be reclaimer. Throttle
    # the state flush: the in-memory state is updated per job under state_lock,
    # but re-serializing the whole growing dict on EVERY job is O(N^2); flushing
    # at most every FLUSH_S keeps it O(N). The interrupt handler and the final
    # write below always persist the current state, so a clean exit never loses
    # a result; only a hard-kill (SIGKILL/power loss) re-runs the <FLUSH_S of
    # jobs completed since the last flush (numbering stays correct — it's scanned
    # from the reports dir, not just state).
    HEARTBEAT_S, FLUSH_S = 5.0, 2.0
    last_heartbeat = last_flush = time.monotonic()

    try:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {pool.submit(_attempt, meta): meta for meta in jobs}
            remaining = set(futures)
            while remaining:
                # TIMED wait, not an unbounded as_completed(): the latter sits in
                # a lock.acquire that CPython only makes signal-interruptible on
                # POSIX, so on Windows a Ctrl-C is deferred until the next future
                # resolves (up to a whole per-job budget). A short timed wait
                # returns to Python bytecode every 0.5s, where the pending signal
                # (or KeyboardInterrupt) is delivered promptly.
                try:
                    done, remaining = wait(remaining, timeout=0.5, return_when=FIRST_COMPLETED)
                except KeyboardInterrupt:
                    _save_and_exit()
                now = time.monotonic()
                if now - last_heartbeat >= HEARTBEAT_S:
                    refresh_process_lock(lock_path)
                    last_heartbeat = now
                for future in done:
                    meta = futures[future]
                    result = future.result()
                    jid = meta["id"]
                    if result is None or result.plan_limit:   # not evaluated
                        not_run.append(jid)
                    elif result.success:
                        report = state["jobs"][jid].get("report", "")
                        score = state["jobs"][jid].get("score", "?")
                        print(f"  [{jid}] {meta['company'] or '?'} -> score={score} {report}")
                        processed += 1
                    else:
                        print(f"  [{jid}] FAILED: {result.error}")
                        failures[jid] = result.countable
                if done and now - last_flush >= FLUSH_S:
                    # Atomic snapshot+write under the lock so concurrent writers
                    # can't interleave or leave a partially-written file.
                    with state_lock:
                        atomic_write_text(state_path, json.dumps(state, indent=2, ensure_ascii=False))
                    last_flush = now
    finally:
        for signum, handler in old_handlers.items():
            if handler is not None:
                try:
                    signal.signal(signum, handler)
                except (ValueError, OSError):
                    pass

    _restore_unfinished(state["jobs"], earlier_errors)
    abandoned = _charge_failed_runs(state["jobs"], failures, processed, previously_failed)

    failure = ""
    if stop.plan_limit and not processed:
        failure = _clip(stop.reason, RUN_ERROR_MAX)
    elif failures and not processed and (not all(failures.values())
                                         or _runs_trouble(failures, processed, previously_failed)):
        failure = _all_failed([state["jobs"][jid]["error"] for jid in failures])
        if not_run:                    # "every" alone would read as the whole queue
            failure += f" ({len(not_run)} more not tried)"
    if stop.reason and not_run:
        cli = HEADLESS_PROVIDERS.get(provider)
        if stop.plan_limit:
            hint = ""
        elif cli:
            hint = f" Check {cli.label}'s sign-in and the model."
        else:
            hint = " Check the API key, the model and the provider's plan."
        print(f"[batch-eval] stopped: {_clip(stop.reason, RUN_ERROR_MAX)} — "
              f"{len(not_run)} job(s) not evaluated, still queued for the next run.{hint}")

    state["status"] = "completed"
    state["completed_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    # Read by daily_digest.run_failure, dated by completed_at.
    state["run_failure"] = failure
    atomic_write_text(state_path, json.dumps(state, indent=2, ensure_ascii=False))
    print(f"[batch-eval] done — processed={processed} failed={len(failures)} "
          f"abandoned={len(abandoned)}")
    if abandoned:
        print("[batch-eval] abandoned jobs are no longer re-queued; "
              "--retry-abandoned puts them back")

    # Merge when we produced results OR when unmerged TSVs are sitting around
    # from an earlier interrupted run. merge-tracker moves merged files out, so
    # a clean run won't re-merge endlessly.
    merge_clean = True
    if processed > 0 or has_pending_tracker_additions(tracker_dir):
        merge_clean = run_merge_tracker(career_ops)
    return EvalRun(processed, merge_clean=merge_clean, failure=failure)


def _parse_argv(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Evaluate pending jobs via a synchronous LLM provider.")
    ap.add_argument("--provider", default=None,
                    help="anthropic|gemini|openai|groq|ollama|claude-code|…")
    ap.add_argument("--model", default=None, help="overrides BATCH_MODEL env var")
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--retry-abandoned", action="store_true",
                    help=f"re-queue jobs abandoned after {MAX_ATTEMPTS} failed runs, "
                         "with a fresh allowance")
    return ap.parse_args(argv)


if __name__ == "__main__":
    line_buffer_stdout()

    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    args = _parse_argv(sys.argv[1:])
    career_ops_path = Path(os.environ.get("CAREER_OPS_PATH", ROOT / "career-ops")).resolve()
    result = run(career_ops_path, args.provider, args.model, args.concurrency, args.dry_run,
                 retry_abandoned=args.retry_abandoned)
    # Exit 1 when every evaluation failed or the tracker merge was not clean;
    # the FAILED lines and run_merge_tracker have already said which and why.
    sys.exit(1 if result.failure or not result.merge_clean else 0)
