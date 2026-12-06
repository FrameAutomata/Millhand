"""run-ui.sh's LAN wiring.

`--lan` is the one flag in this repo that changes who can reach the process, so
what it does is worth pinning rather than reading: it must bind 0.0.0.0, set
UI_LAN for the server, and REFUSE outright when UI_PASSWORD is not in the
exported environment. That last one is the whole safety story on the shell
side — the server refuses too, but only the launcher can fail before uvicorn
binds, and only the server can see a password that lives in .env. Both halves
exist because neither can see what the other sees.

The test runs the real run-ui.sh against a stub root whose `python` records its
argv and the LAN env, the same shape as tests/test_run_sh_flags.py. There is
one launcher on every platform: Windows runs this same script in Git Bash, so
on the Windows leg of tests.yml these tests run it there (tests.conftest's
find_bash), and every path a stub is given is written with forward slashes.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import BASH, needs_bash

# Per-test, not module-wide: TestLaunchersOptIntoLoopbackTrust below reads
# run-ui.sh as text and needs no bash at all.

REPO_ROOT = Path(__file__).resolve().parent.parent

# run-ui.sh invokes python twice — the dependency probe (`-c "import uvicorn…"`)
# and the uvicorn exec — so every assertion below is a membership test over the
# whole recording. UI_LAN is recorded per invocation because "the flag was
# passed" and "the server was told" are two different claims; the two Git Bash
# settings (PYTHONIOENCODING, MSYS2_ENV_CONV_EXCL) for the same reason.
_PY_RECORDER = """#!/usr/bin/env bash
printf 'ARGS %s\\n' "$*" >> "{out}"
printf 'UI_LAN=%s\\n' "${{UI_LAN:-}}" >> "{out}"
printf 'PYTHONIOENCODING=%s\\n' "${{PYTHONIOENCODING:-}}" >> "{out}"
printf 'MSYS2_ENV_CONV_EXCL=%s\\n' "${{MSYS2_ENV_CONV_EXCL:-}}" >> "{out}"
"""


@pytest.fixture
def stub_root(tmp_path):
    """A fake repo root: the real run-ui.sh over a recording python."""
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    py = tmp_path / ".venv" / "bin" / "python"
    py.write_text(_PY_RECORDER.format(out=(tmp_path / "py_args.txt").as_posix()))
    py.chmod(0o755)
    shutil.copy(REPO_ROOT / "run-ui.sh", tmp_path / "run-ui.sh")
    (tmp_path / "run-ui.sh").chmod(0o755)
    return tmp_path


def _run(root, *args, password=None):
    env = {k: v for k, v in os.environ.items() if k not in ("UI_LAN", "UI_PASSWORD")}
    if password is not None:
        env["UI_PASSWORD"] = password
    return subprocess.run(
        [BASH, (root / "run-ui.sh").as_posix(), *args],
        capture_output=True, text=True, cwd=root, env=env,
    )


def _recording(root):
    path = root / "py_args.txt"
    return path.read_text(encoding="utf-8") if path.exists() else ""


@needs_bash
def test_default_run_stays_on_loopback(stub_root):
    """No flag, no change: uvicorn is started without --host, so it keeps its
    127.0.0.1 default and the server never sees UI_LAN."""
    r = _run(stub_root)
    assert r.returncode == 0, r.stderr
    rec = _recording(stub_root)
    assert "-m uvicorn pipeline.app.server:app --port 8000" in rec
    assert "--host" not in rec
    assert "UI_LAN=1" not in rec


@needs_bash
def test_lan_binds_every_interface_and_tells_the_server(stub_root):
    r = _run(stub_root, "--lan", password="a-long-passphrase")
    assert r.returncode == 0, r.stderr
    rec = _recording(stub_root)
    assert "--host 0.0.0.0" in rec
    # The env the uvicorn process inherits is what turns the guard on; a flag
    # the server can't see would bind the world with the loopback-only rules.
    assert "UI_LAN=1" in rec


@needs_bash
def test_lan_refuses_without_a_password(stub_root):
    """The refusal is the feature. Exit non-zero, say which variable, and never
    reach uvicorn — a bound port with no password cannot be un-bound by a
    warning the user scrolled past."""
    r = _run(stub_root, "--lan")
    assert r.returncode != 0
    assert "UI_PASSWORD" in r.stderr
    assert "--host" not in _recording(stub_root)


@needs_bash
def test_lan_composes_with_port(stub_root):
    r = _run(stub_root, "--lan", "--port", "8123", password="x")
    assert r.returncode == 0, r.stderr
    rec = _recording(stub_root)
    assert "--port 8123" in rec and "--host 0.0.0.0" in rec


@needs_bash
@pytest.mark.skipif(sys.platform == "win32",
                    reason="the stub interpreter is a shell script, which Windows "
                           "will not start under a .exe name")
def test_a_windows_venv_is_used(stub_root):
    """A venv made on Windows keeps its interpreter at Scripts\\python.exe and
    has no bin/ at all; run-ui.sh starts uvicorn from whichever setup made."""
    venv = stub_root / ".venv"
    (venv / "Scripts").mkdir()
    (venv / "bin" / "python").rename(venv / "Scripts" / "python.exe")
    (venv / "bin").rmdir()
    r = _run(stub_root)
    assert r.returncode == 0, r.stderr
    assert "-m uvicorn pipeline.app.server:app --port 8000" in _recording(stub_root)


@needs_bash
def test_python_is_told_to_write_utf8(stub_root, monkeypatch):
    """Under mintty, Git Bash's terminal, native Windows Python sees a pipe and
    would print in cp1252, raising on an emoji in a job title. A value the
    person set is kept."""
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    assert _run(stub_root).returncode == 0
    assert "PYTHONIOENCODING=utf-8" in _recording(stub_root)
    (stub_root / "py_args.txt").unlink()
    monkeypatch.setenv("PYTHONIOENCODING", "latin-1")
    assert _run(stub_root).returncode == 0
    assert "PYTHONIOENCODING=latin-1" in _recording(stub_root)


@needs_bash
def test_lan_keeps_git_bash_off_the_password(stub_root, monkeypatch):
    """Git Bash rewrites an env value that looks like a POSIX path on its way to
    a native program, so a password starting with "/" would never match. Under
    --lan, UI_PASSWORD is added to MSYS2_ENV_CONV_EXCL, ahead of anything the
    person already excluded; without --lan nothing is added."""
    monkeypatch.delenv("MSYS2_ENV_CONV_EXCL", raising=False)
    assert _run(stub_root).returncode == 0
    assert "MSYS2_ENV_CONV_EXCL=\n" in _recording(stub_root)
    (stub_root / "py_args.txt").unlink()
    monkeypatch.setenv("MSYS2_ENV_CONV_EXCL", "MY_VAR")
    assert _run(stub_root, "--lan", password="/starts-with-a-slash").returncode == 0
    assert "MSYS2_ENV_CONV_EXCL=UI_PASSWORD;MY_VAR\n" in _recording(stub_root)


@needs_bash
def test_unknown_flag_still_refused(stub_root):
    r = _run(stub_root, "--nope")
    assert r.returncode != 0
    assert "unknown arg" in r.stdout + r.stderr


class TestLaunchersOptIntoLoopbackTrust:
    """`UI_TRUST_LOOPBACK_PEER` is off by default so a HOSTED instance behind a
    reverse proxy cannot have its loopback-only routes reached through the
    proxy — the proxy is the TCP peer, and a bare `proxy_pass` sends no
    forwarded header to give that away.

    This launcher is the opposite case: someone at the machine. Without
    the opt-in, `--lan` on a laptop would refuse Reset, Update and the Setup
    wizard to the person who started it, which is the wrong half of the trade."""

    def test_bash_sets_it_under_lan(self):
        sh = (REPO_ROOT / "run-ui.sh").read_text(encoding="utf-8")
        lan_block = sh[sh.index("if [[ -n \"$lan\" ]]"):]
        assert "export UI_TRUST_LOOPBACK_PEER=1" in lan_block
        # ...and only there: an unconditional export would defeat the default.
        assert sh.count("UI_TRUST_LOOPBACK_PEER") == 1

    def test_the_name_matches_the_server_constant(self):
        """A typo here is silent: the launcher would export a variable nothing
        reads, and the admin would simply lose their own routes."""
        from pipeline.app import server
        sh = (REPO_ROOT / "run-ui.sh").read_text(encoding="utf-8")
        assert server.UI_TRUST_LOOPBACK_PEER_ENV in sh


class TestNoLauncherNamesAnOwner:
    """UI_REMOTE_OWNER says whose sign-in may change the board, and only a
    deployment that signs each person in before the board can vouch for that.
    `--lan` gives everyone on the network one shared password, which makes
    nobody an owner; a launcher that set the name would hand the owner's
    routes to every phone that knows it."""

    def test_no_launcher_sets_it(self):
        from pipeline.app import server
        name = re.escape(server.UI_REMOTE_OWNER_ENV)
        sets_it = re.compile(rf"\b{name}\s*=|\bexport\s+(?:-\w+\s+)*{name}\b")
        for script in ("run-ui.sh", "run.sh", "setup.sh"):
            text = (REPO_ROOT / script).read_text(encoding="utf-8")
            assert not sets_it.search(text), f"{script} sets {server.UI_REMOTE_OWNER_ENV}"
