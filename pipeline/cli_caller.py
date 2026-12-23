"""Ask an agent CLI one question on its own login, as an LLM caller (#299).

`build(cli, model)` returns the same `(system, user) -> str` every provider
caller is, so a person's Claude plan can pay for evaluations, cover letters and
résumés. Only what `agent_cli.HeadlessCli` describes can be asked this way.

What this module holds itself to:

- **It never bills an API key.** The child gets no key and no `ANTHROPIC_*` or
  `CLAUDE*` variable that could move the bill, and the CLI must report a plan
  login before the first call. An answer that says it used a key or paid usage
  credits is kept, and nothing more is sent.
- **The prompt holds nothing but the prompt.** No tools, settings, CLAUDE.md,
  `@file` expansion or environment details; an empty working directory. Claude
  Code still attaches the account's email address and offers no way to stop it,
  so an answer that uses an address found nowhere else in the request is thrown
  away.
- **It leaves nothing behind**: the system prompt is a file only this user can
  read, removed with its directory, and a child is killed with its process
  group when it outlives the timeout or the run.

Stdlib only.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from pipeline._batch_common import (
    COMPLETE_STOPS,
    JOB_SHAPED_STOPS,
    IncompleteResponse,
    PlanLimitReached,
    _clip,
    node_env,
)
from pipeline.agent_cli import AgentCli

# A plan is one person's, shared with whatever else they are doing with it.
# Held here rather than by a caller so it covers evaluations, the tailoring
# pool and the UI's threads alike.
MAX_CONCURRENT = 2
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)

_PREFIX = "millhand-cli-"
# Our own directories this old are left over from a process that was killed.
_STALE_SECONDS = 3600.0
_AUTH_TIMEOUT = 60.0

# Re-entrant because `stop_all` runs from a signal handler, which may land on a
# thread that already holds it.
_live_lock = threading.RLock()
_live: dict = {}  # pid -> (Popen, its directory)
_stopping = False

# Claude Code's words for a plan that has no room, as opposed to a throttle,
# which says it is "not your usage limit".
_LIMIT_TEXT_RE = re.compile(
    r"hit your [\w ]{0,40}?limit|usage limit reached|out of (?:extra usage|usage credits)"
    r"|(?:monthly )?spend limit", re.IGNORECASE)
_NOT_PLAN = "not your usage limit"
_ADDRESS_RE = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}")


class CliNotReady(RuntimeError):
    """The CLI cannot be used as it stands. The message is one sentence for the
    person, saying what to do."""


class CliError(RuntimeError):
    """A call failed. `status_code` is the API's, where the CLI passed one on,
    which is what the retry rules read."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def child_env(cli: AgentCli, env=None) -> dict[str, str]:
    """The environment of a headless call: the usual one without credentials,
    then without everything that could redirect or re-bill the call."""
    headless = cli.headless
    keep = {name.upper() for name in headless.keep_env}
    out = {name: value for name, value in node_env(env).items()
           if name.upper() in keep or not name.upper().startswith(headless.drop_prefixes)}
    out.update(headless.switches)
    return out


def _new_group() -> dict:
    """Popen arguments that put the child in a group `_kill_tree` can take down."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _kill_tree(proc) -> None:
    """Kill the child and whatever it started."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def stop_all() -> None:
    """Kill every live call and remove its files, and start no more: for a
    process that is about to end without unwinding (`os._exit`)."""
    global _stopping
    with _live_lock:
        _stopping = True
        live = list(_live.values())
        _live.clear()
    for proc, workdir in live:
        _kill_tree(proc)
        shutil.rmtree(workdir, ignore_errors=True)


atexit.register(stop_all)


def _sweep_stale(older_than: float) -> None:
    """Remove directories of ours that a killed process left behind."""
    for path in Path(tempfile.gettempdir()).glob(f"{_PREFIX}*"):
        try:
            info = path.lstat()
        except OSError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            continue
        if time.time() - info.st_mtime >= older_than:
            shutil.rmtree(path, ignore_errors=True)


def _run(argv: list, stdin: str, env: dict, timeout: float,
         system: str | None = None, system_flag: str = "") -> tuple[int, str, str]:
    """Run one child in a fresh directory and return (exit code, stdout, stderr).

    `system`, when given, is written to a file there and named on the argv."""
    workdir = Path(tempfile.mkdtemp(prefix=_PREFIX))  # 0700
    proc = None
    finished = False
    try:
        if system is not None:
            system_file = workdir / "system.txt"
            fd = os.open(system_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as handle:
                handle.write(system)
            argv = [*argv, system_flag, str(system_file)]
        cwd = workdir / "cwd"
        cwd.mkdir(mode=0o700)
        with _live_lock:
            if _stopping:
                raise CliError("the run is stopping, so nothing more is sent")
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    **_new_group())
            _live[proc.pid] = (proc, workdir)
        try:
            out, err = proc.communicate(stdin.encode("utf-8", errors="replace"), timeout=timeout)
        except subprocess.TimeoutExpired:
            raise CliError(f"{Path(argv[0]).name} gave no answer within {timeout:g}s "
                           "(timed out)") from None
        finished = True
        return (proc.returncode, out.decode("utf-8", errors="replace"),
                err.decode("utf-8", errors="replace"))
    finally:
        if proc is not None:
            if not finished:
                # Timed out or interrupted. The group, not just the child: it
                # may have left a grandchild holding the pipe open.
                _kill_tree(proc)
                try:
                    proc.communicate(timeout=10)  # reap it and close the pipes
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
            with _live_lock:
                _live.pop(proc.pid, None)
        shutil.rmtree(workdir, ignore_errors=True)


def _signed_in(path: str, cli: AgentCli, env: dict) -> str:
    """The account's email address ("" if unreported) when the CLI would bill
    the plan; CliNotReady otherwise. Nothing else it prints is read, and none
    of it is logged: it names the person and their organisation."""
    try:
        _, out, _ = _run([path, *cli.headless.auth_argv], "", env, _AUTH_TIMEOUT)
    except (OSError, CliError):
        out = ""
    try:
        info = json.loads(out)
        method = str(info.get("authMethod")) if info.get("loggedIn") else "none"
    except (ValueError, AttributeError):
        raise CliNotReady(f"Could not read {cli.label}'s sign-in state, so it is not used. "
                          f"Check that `{cli.binary} auth status` works.") from None
    if method == cli.headless.auth_method:
        return str(info.get("email") or "")
    if method == "none":
        raise CliNotReady(f"{cli.label} is not signed in. Run `{cli.binary}` and sign in "
                          "with your Claude plan.")
    shown = method if re.fullmatch(r"[\w.]{1,30}", method) else "another sign-in"
    raise CliNotReady(f"{cli.label} would bill {shown}, not your Claude plan, so it is not "
                      f"used. Run `{cli.binary}` and sign in with your plan.")


def _events(out: str) -> list[dict]:
    events = []
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _said(text: str) -> str:
    """CLI output fit for a log, a state file or a message: short, one line,
    and with no address in it."""
    return _clip(_ADDRESS_RE.sub("<address>", " ".join(text.split())), 200)


def _resets(limits: list[dict]) -> str:
    for info in limits:
        when = info.get("resetsAt")
        if info.get("status") == "rejected" and isinstance(when, (int, float)):
            try:
                return f" (resets {time.strftime('%a %H:%M', time.localtime(when))})"
            except (OverflowError, ValueError, OSError):
                return ""
    return ""


def build(cli: AgentCli, model: str, *, effort: str | None = None,
          timeout: float = 180.0) -> Callable[[str, str], str]:
    """A caller that asks `cli` on the person's own login.

    Raises CliNotReady here, before anything is sent, when the CLI is missing
    or would bill anything but the plan. One process asks once per caller."""
    headless = cli.headless
    path = shutil.which(cli.binary)  # the full path, so an npm .cmd shim runs
    if path is None:
        raise CliNotReady(f"{cli.label} is not installed (`{cli.binary}` is not on PATH): "
                          f"{cli.install_hint}")
    env = child_env(cli)
    _sweep_stale(max(_STALE_SECONDS, 2 * timeout))
    account = _signed_in(path, cli, env)
    argv = [path, *headless.argv, cli.model_flag, model]
    if effort:
        argv += [headless.effort_flag, effort]
    spent: list[str] = []  # why nothing more may be sent

    def stop_sending(why: str) -> None:
        if not spent:
            print(f"[{headless.provider}] {why}")
        spent.append(why)

    def call(system: str, user: str) -> str:
        with _slots:
            # Read after the wait: a call that finished meanwhile may have
            # used up the plan.
            if spent:
                raise PlanLimitReached(spent[0])
            code, out, err = _run(argv, user, env, timeout,
                                  system=system, system_flag=headless.system_prompt_flag)
        events = _events(out)
        results = [e for e in events if e.get("type") == "result"]
        limits = [e["rate_limit_info"] for e in events
                  if e.get("type") == "rate_limit_event" and isinstance(e.get("rate_limit_info"), dict)]
        # An answer that was billed is kept; what stops is the next call.
        if any(info.get("isUsingOverage") is True for info in limits):
            stop_sending(f"{cli.label} began spending paid usage credits, so nothing more is "
                         "sent. Turn usage credits off in your Claude settings, or wait for "
                         "the plan limit to reset.")
        for event in events:
            if event.get("type") == "system" and event.get("subtype") == "init":
                source = event.get("apiKeySource")
                if source is not None and source not in headless.plan_key_sources:
                    stop_sending(f"{cli.label} used an API key rather than your plan, so "
                                 "nothing more is sent.")
        if not results:
            raise CliError(f"{cli.binary} exited with {code} and no result: "
                           f"{_said(err) or 'no error text'}")
        result = results[-1]
        text = result.get("result") if isinstance(result.get("result"), str) else ""
        stop = result.get("stop_reason")
        # `subtype` says "success" on a failed call too.
        failed = bool(result.get("is_error")) or code != 0
        status = result.get("api_error_status")
        if not isinstance(status, int):
            status = None
        if failed and _NOT_PLAN not in text.lower() and (status == 429 or _LIMIT_TEXT_RE.search(text)):
            message = f"{cli.label} plan limit: {_said(text) or 'reached'}{_resets(limits)}"
            stop_sending(message)
            raise PlanLimitReached(message)
        # At its output cap the CLI carries on by itself, and `result` is then
        # only the last piece, reported as a success: an answer with no
        # beginning. There is no setting to turn that off, so more than one
        # turn means cut off (with no tools there is no other reason for one).
        turns = result.get("num_turns")
        cut = (any(e.get("type") == "assistant" and e.get("error") == "max_output_tokens" for e in events)
               or (not failed and isinstance(turns, int) and turns > 1))
        if stop in JOB_SHAPED_STOPS or cut:
            why = stop if stop in JOB_SHAPED_STOPS else "max_tokens"
            raise IncompleteResponse(f"{headless.provider} returned empty content (stop_reason={why})")
        if failed:
            raise CliError(f"{cli.binary} failed: {_said(text) or _said(err) or f'exit {code}'}",
                           status_code=status)
        if not text or stop not in COMPLETE_STOPS:
            raise CliError(f"{headless.provider} returned empty content (stop_reason={stop})")
        if account and account.lower() in text.lower() and account.lower() not in (system + user).lower():
            raise CliError(f"{cli.label}'s answer used the account's email address, which is in "
                           "none of the documents it was given, so it was thrown away")
        return text

    return call
