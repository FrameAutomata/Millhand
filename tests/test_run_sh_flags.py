"""run.sh flag routing: batch-runner options must reach batch-runner.

run.sh sends anything it doesn't recognize to orchestrate.py, which calls
parse_args and exits on an unknown flag. That made every batch-runner.sh option
unreachable: `./run.sh --batch --parallel 4` handed --parallel to the
orchestrator and died before scraping. --parallel is what decides whether a
few-hundred-job queue finishes at all, so the routing is worth pinning.

The test runs the real run.sh against a stub root — a recording `python`, a
recording batch-runner.sh, and a profile.yml so the first-run wizard gate stays
shut — and asserts which program each flag landed in.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from pipeline.agent_cli import batch_clis
from tests.conftest import BASH, needs_bash

# On Windows these run under Git Bash (tests.conftest.find_bash), the shell
# Windows users run run.sh in, so the Windows leg of tests.yml is where run.sh
# meets Git Bash before a person does. Every path a stub script is given is
# written with forward slashes (`.as_posix()`), which Git Bash and Linux read
# alike, and a path the stubs record is matched by its file name (`_at`), since
# under Git Bash run.sh sees its root as /c/... where Python sees C:\....
pytestmark = needs_bash

REPO_ROOT = Path(__file__).resolve().parent.parent

# Appends, because run.sh --batch now invokes python FIVE times —
# `-m pipeline.agent_cli --check-batch` first (ahead of the first-run profile
# gate and the scrape), orchestrate.py,
# `-m pipeline.agent_cli --resolved` to learn the agent CLI, `--resolved-model`
# for the model it starts with (when OLLAMA_MODEL is unset), then
# `-m pipeline.merge_additions` after the runner — and every assertion below is
# a membership test over the whole recording.
_RECORDER = """#!/usr/bin/env bash
printf '%s\\n' "$@" >> "{out}"
"""

# The python stub also answers `--resolved` and `--resolved-model` the way the
# registry would, since run.sh captures that stdout as the `--cli` / `--model`
# it forwards to batch-runner.sh.
STUB_CLI = "stubcli"
STUB_MODEL = "stub/model"
_PY_RECORDER = _RECORDER + """case " $* " in
  *" --resolved "*) echo "{cli}" ;;
  *" --resolved-model "*) echo "{model}" ;;
esac
"""

# The same answers the way Python on Windows prints them: every line ends CRLF.
_PY_RECORDER_CRLF = _RECORDER + """case " $* " in
  *" --resolved "*) printf '%s\\r\\n' "{cli}" ;;
  *" --resolved-model "*) printf '%s\\r\\n' "{model}" ;;
esac
"""


# For the #187 tests: `-m pipeline.agent_cli …` goes to the REAL registry — the
# repo's pipeline/ is linked into the stub root, which is the cwd run.sh gives
# it — so the refusal under test is agent_cli's own. Every other call
# (orchestrate.py, merge_additions) is only recorded.
_PY_REAL_REGISTRY = _RECORDER + """case " $* " in
  *" -m pipeline.agent_cli "*) exec "{python}" "$@" ;;
esac
"""


@pytest.fixture
def stub_root(tmp_path):
    """A fake repo root: real run.sh, recording python + batch-runner."""
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / "career-ops" / "batch").mkdir(parents=True)
    (tmp_path / "career-ops" / "config").mkdir(parents=True)
    # Present so run.sh's "Profile not found" gate doesn't shell out to node.
    (tmp_path / "career-ops" / "config" / "profile.yml").write_text("x: 1\n")

    py = tmp_path / ".venv" / "bin" / "python"
    py.write_text(_PY_RECORDER.format(out=(tmp_path / "orch_args.txt").as_posix(), cli=STUB_CLI, model=STUB_MODEL))
    py.chmod(0o755)

    runner = tmp_path / "career-ops" / "batch" / "batch-runner.sh"
    runner.write_text(_RECORDER.format(out=(tmp_path / "batch_args.txt").as_posix()))
    runner.chmod(0o755)

    (tmp_path / "orchestrate.py").write_text("")
    shutil.copy(REPO_ROOT / "run.sh", tmp_path / "run.sh")
    (tmp_path / "run.sh").chmod(0o755)
    return tmp_path


def _run(root, *args, **env_overrides):
    # Without OLLAMA_MODEL: run.sh reads it, and a developer's own value would
    # short-circuit the model-resolution assertions below.
    env = {k: v for k, v in os.environ.items() if k != "OLLAMA_MODEL"}
    env.update(env_overrides)
    return subprocess.run(
        [BASH, (root / "run.sh").as_posix(), *args],
        capture_output=True, text=True, cwd=root, env=env, timeout=120,
    )


def _at(recorded, name):
    """Index of the first recorded argument naming the stub root's `name`.

    By file name, not by full path: run.sh passes `$root/<name>`, and under Git
    Bash `$root` is /c/Users/... while Python's spelling is C:\\Users\\....
    ValueError when absent, like list.index."""
    for i, arg in enumerate(recorded):
        if arg.replace("\\", "/").endswith("/" + name):
            return i
    raise ValueError(f"{name} not recorded")


def _has(recorded, name):
    try:
        _at(recorded, name)
        return True
    except ValueError:
        return False


def _recorded(root, name):
    f = root / name
    # Bytes, not read_text(): universal newlines would turn a stray \r into a
    # line break, and a CR in an argument is exactly what TestGitBashShapes
    # looks for.
    return f.read_bytes().decode("utf-8").split("\n") if f.exists() else []


class TestBatchFlagForwarding:
    def test_value_flags_reach_batch_runner_not_orchestrate(self, stub_root):
        proc = _run(stub_root, "--batch", "--parallel", "4", "--limit", "10")
        assert proc.returncode == 0, proc.stderr

        batch = _recorded(stub_root, "batch_args.txt")
        assert "--parallel" in batch and "4" in batch
        assert "--limit" in batch and "10" in batch

        # The bug: these used to land here and abort the run.
        orch = _recorded(stub_root, "orch_args.txt")
        assert "--parallel" not in orch
        assert "--limit" not in orch

    def test_boolean_flags_reach_batch_runner(self, stub_root):
        proc = _run(stub_root, "--batch", "--retry-failed", "--resume-paused")
        assert proc.returncode == 0, proc.stderr
        batch = _recorded(stub_root, "batch_args.txt")
        assert "--retry-failed" in batch
        assert "--resume-paused" in batch

    def test_orchestrate_flags_still_reach_orchestrate(self, stub_root):
        """Forwarding must not swallow the orchestrator's own flags."""
        proc = _run(stub_root, "--batch", "--skip-scrape", "--parallel", "2")
        assert proc.returncode == 0, proc.stderr
        assert "--skip-scrape" in _recorded(stub_root, "orch_args.txt")
        assert "--parallel" in _recorded(stub_root, "batch_args.txt")

    def test_retry_abandoned_is_the_orchestrators_not_the_runners(self, stub_root):
        """Two retry flags, two programs: --retry-failed is batch-runner's
        (--batch), --retry-abandoned is the --evaluate-batch evaluator's (#206)."""
        proc = _run(stub_root, "--evaluate-batch", "--retry-abandoned")
        assert proc.returncode == 0, proc.stderr
        assert "--retry-abandoned" in _recorded(stub_root, "orch_args.txt")
        assert not (stub_root / "batch_args.txt").exists()

    def test_batch_flag_without_batch_is_an_error(self, stub_root):
        """Without --batch these reach nothing, so refuse rather than run a
        full scrape and drop them silently."""
        proc = _run(stub_root, "--parallel", "4")
        assert proc.returncode == 2
        assert "--parallel" in proc.stderr
        assert not (stub_root / "batch_args.txt").exists()

    def test_existing_flags_unchanged(self, stub_root):
        proc = _run(stub_root, "--batch", "--skip-pdf", "--min-score", "3")
        assert proc.returncode == 0, proc.stderr
        batch = _recorded(stub_root, "batch_args.txt")
        assert "--skip-pdf" in batch
        assert "--min-score" in batch and "3" in batch


class TestAgentCliResolution:
    """The `--cli` run.sh forwards comes from `python -m pipeline.agent_cli
    --resolved`, which reads .env — so a CLI chosen in the Setup wizard is
    honoured — and owns the default. run.sh carries no default of its own
    (tests/test_agent_cli.py::TestWrapperMirror pins the text)."""

    def test_cli_comes_from_the_registry_resolver(self, stub_root):
        proc = _run(stub_root, "--batch")
        assert proc.returncode == 0, proc.stderr
        orch = _recorded(stub_root, "orch_args.txt")
        assert "pipeline.agent_cli" in orch and "--resolved" in orch
        batch = _recorded(stub_root, "batch_args.txt")
        assert batch[batch.index("--cli") + 1] == STUB_CLI
        # The banner names the CLI (and the model, which the next test pins).
        assert f"({STUB_CLI} / " in proc.stdout

    def test_batch_cli_env_is_not_read_by_the_wrapper(self, stub_root):
        # The wrapper must not short-circuit the resolver with the raw env
        # value: the registry validates and lower-cases it, and warns on a typo.
        proc = subprocess.run(
            [BASH, (stub_root / "run.sh").as_posix(), "--batch"],
            capture_output=True, text=True, cwd=stub_root,
            env={**os.environ, "BATCH_CLI": "Something-Else"},
        )
        assert proc.returncode == 0, proc.stderr
        batch = _recorded(stub_root, "batch_args.txt")
        assert batch[batch.index("--cli") + 1] == STUB_CLI

    def test_model_comes_from_the_registry_resolver_after_the_cli(self, stub_root):
        # AGENT_MODEL / the registry default reach --batch as batch-runner's
        # --model; before this, only OLLAMA_MODEL did, so a gemini --batch ran
        # on the CLI's own ~20 req/day default model.
        proc = _run(stub_root, "--batch")
        assert proc.returncode == 0, proc.stderr
        assert "--resolved-model" in _recorded(stub_root, "orch_args.txt")
        batch = _recorded(stub_root, "batch_args.txt")
        assert batch[batch.index("--cli") + 1] == STUB_CLI
        assert batch.index("--model") > batch.index("--cli")
        assert batch[batch.index("--model") + 1] == STUB_MODEL
        assert f"({STUB_CLI} / {STUB_MODEL})" in proc.stdout

    def test_ollama_model_outranks_the_resolver(self, stub_root):
        # The older --batch-only name still wins when set, and the resolver is
        # not even asked.
        proc = subprocess.run(
            [BASH, (stub_root / "run.sh").as_posix(), "--batch"],
            capture_output=True, text=True, cwd=stub_root,
            env={**os.environ, "OLLAMA_MODEL": "local:7b"},
        )
        assert proc.returncode == 0, proc.stderr
        assert "--resolved-model" not in _recorded(stub_root, "orch_args.txt")
        batch = _recorded(stub_root, "batch_args.txt")
        assert batch[batch.index("--model") + 1] == "local:7b"

    def test_an_empty_model_resolution_passes_no_model_flag(self, stub_root):
        # "" means the CLI's own default — batch-runner must not see
        # `--model ""`.
        py = stub_root / ".venv" / "bin" / "python"
        py.write_text(_PY_RECORDER.format(out=(stub_root / "orch_args.txt").as_posix(), cli=STUB_CLI, model=""))
        proc = _run(stub_root, "--batch")
        assert proc.returncode == 0, proc.stderr
        batch = _recorded(stub_root, "batch_args.txt")
        assert "--model" not in batch
        assert f"({STUB_CLI})" in proc.stdout

    def test_an_empty_resolution_is_an_error_not_a_blank_cli(self, stub_root):
        py = stub_root / ".venv" / "bin" / "python"
        py.write_text(_RECORDER.format(out=(stub_root / "orch_args.txt").as_posix()))
        proc = _run(stub_root, "--batch")
        assert proc.returncode == 1
        assert "could not resolve the agent CLI" in proc.stderr
        assert not (stub_root / "batch_args.txt").exists()


class TestGitBashShapes:
    """How run.sh's world differs on Windows, where it runs in Git Bash. The
    CRLF and encoding cases run on every host, the Windows leg included; the
    Scripts venv layout runs everywhere but Windows, because its stub
    interpreter is a shell script and Windows will not start one named .exe
    (on the Windows leg the stub stays at bin/python)."""

    def test_python_is_told_to_write_utf8(self, stub_root, monkeypatch):
        # Under mintty, Git Bash's terminal, native Windows Python sees a pipe
        # and would print in cp1252, raising on an emoji in a job title. A
        # value the person set is kept.
        py = stub_root / ".venv" / "bin" / "python"
        out = (stub_root / "enc.txt").as_posix()
        py.write_text(f"""#!/usr/bin/env bash
printf '%s\\n' "${{PYTHONIOENCODING:-}}" >> "{out}"
""")
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
        assert _run(stub_root, "--skip-scrape").returncode == 0
        assert _recorded(stub_root, "enc.txt")[0] == "utf-8"
        (stub_root / "enc.txt").unlink()
        assert _run(stub_root, "--skip-scrape", PYTHONIOENCODING="latin-1").returncode == 0
        assert _recorded(stub_root, "enc.txt")[0] == "latin-1"

    def test_a_crlf_resolution_reaches_the_runner_without_its_cr(self, stub_root):
        # Python on Windows ends its lines with CRLF, and `$(...)` strips only
        # the LF: without run.sh's `tr -d '\r'` the runner was handed
        # `--cli 'stubcli\r'`, a CLI it does not know.
        py = stub_root / ".venv" / "bin" / "python"
        py.write_text(_PY_RECORDER_CRLF.format(
            out=(stub_root / "orch_args.txt").as_posix(), cli=STUB_CLI, model=STUB_MODEL))
        proc = _run(stub_root, "--batch")
        assert proc.returncode == 0, proc.stderr
        batch = _recorded(stub_root, "batch_args.txt")
        assert batch[batch.index("--cli") + 1] == STUB_CLI
        assert batch[batch.index("--model") + 1] == STUB_MODEL
        assert not any("\r" in arg for arg in batch)

    @pytest.mark.skipif(sys.platform == "win32",
                        reason="the stub interpreter is a shell script, which Windows "
                               "will not start under a .exe name")
    def test_a_windows_venv_is_used(self, stub_root):
        # A venv made on Windows keeps its interpreter at Scripts\python.exe,
        # and there is no bin/ at all.
        venv = stub_root / ".venv"
        (venv / "Scripts").mkdir()
        (venv / "bin" / "python").rename(venv / "Scripts" / "python.exe")
        (venv / "bin").rmdir()
        proc = _run(stub_root, "--batch")
        assert proc.returncode == 0, proc.stderr
        orch = _recorded(stub_root, "orch_args.txt")
        assert "--check-batch" in orch and _has(orch, "orchestrate.py")
        assert "pipeline.merge_additions" in orch
        batch = _recorded(stub_root, "batch_args.txt")
        assert batch[batch.index("--cli") + 1] == STUB_CLI


class TestBatchCliCheckedBeforeTheScrape:
    """#187: career-ops' runner rejects a `--cli` it does not know, and it used
    to get the chance only after run.sh had run the whole scrape, filter,
    screen, bridge and batch-prep. run.sh now asks the registry first — ahead
    of the first-run profile gate too; these run the real run.sh against the
    real `--check-batch`, so the order and the refusal are both the code's, not
    a stub's. Stderr is matched by containment: the real registry loads the
    checkout's real .env, which may add lines of its own."""

    @pytest.fixture
    def real_registry_root(self, stub_root):
        try:
            (stub_root / "pipeline").symlink_to(REPO_ROOT / "pipeline", target_is_directory=True)
        except OSError:
            # Windows without Developer Mode refuses an unprivileged symlink.
            shutil.copytree(REPO_ROOT / "pipeline", stub_root / "pipeline",
                            ignore=shutil.ignore_patterns("__pycache__"))
        py = stub_root / ".venv" / "bin" / "python"
        py.write_text(_PY_REAL_REGISTRY.format(out=(stub_root / "orch_args.txt").as_posix(), python=Path(sys.executable).as_posix()))
        return stub_root

    @pytest.fixture
    def fresh_copy(self, real_registry_root, tmp_path_factory):
        """No profile.yml, so run.sh's first-run gate opens, and a `node` on
        PATH that records into the same file as python, so the order of the
        setup interview against the check and the scrape is one list."""
        root = real_registry_root
        (root / "career-ops" / "config" / "profile.yml").unlink()
        bindir = tmp_path_factory.mktemp("bin")
        node = bindir / "node"
        node.write_text(_RECORDER.format(out=(root / "orch_args.txt").as_posix()))
        node.chmod(0o755)
        return root, f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"

    def test_a_fresh_copy_is_refused_before_the_setup_interview(self, fresh_copy):
        root, path = fresh_copy
        proc = _run(root, "--batch", BATCH_CLI="agy", PATH=path)
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert "cannot run --batch" in proc.stderr
        recorded = _recorded(root, "orch_args.txt")
        assert "--check-batch" in recorded
        assert not _has(recorded, "setup-profile.mjs")   # no interview
        assert not _has(recorded, "orchestrate.py")

    def test_a_fresh_copy_with_a_runnable_cli_goes_on_to_setup(self, fresh_copy):
        root, path = fresh_copy
        proc = _run(root, "--batch", BATCH_CLI=batch_clis()[-1].id, PATH=path)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        recorded = _recorded(root, "orch_args.txt")
        check = recorded.index("--check-batch")
        setup = _at(recorded, "setup-profile.mjs")
        assert check < setup < _at(recorded, "orchestrate.py")

    def test_a_cli_the_runner_cannot_run_stops_before_the_scrape(self, real_registry_root):
        root = real_registry_root
        proc = _run(root, "--batch", BATCH_CLI="agy")
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert "BATCH_CLI=agy" in proc.stderr and "cannot run --batch" in proc.stderr
        recorded = _recorded(root, "orch_args.txt")
        assert "--check-batch" in recorded
        assert not _has(recorded, "orchestrate.py")    # nothing was scraped
        assert not (root / "batch_args.txt").exists()

    def test_a_cli_the_runner_runs_goes_through(self, real_registry_root):
        # Not the default, so the --cli that reaches the runner demonstrably
        # came from BATCH_CLI. Which CLIs pass is TestBatchRefusal's (in-process)
        # and the contract test's (the real runner); this is the wrapper's path.
        cli = batch_clis()[-1].id
        root = real_registry_root
        proc = _run(root, "--batch", BATCH_CLI=cli)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        recorded = _recorded(root, "orch_args.txt")
        assert recorded.index("--check-batch") < _at(recorded, "orchestrate.py")
        batch = _recorded(root, "batch_args.txt")
        assert batch[batch.index("--cli") + 1] == cli

    def test_without_batch_an_apply_only_cli_is_not_refused(self, real_registry_root):
        # agy is a valid choice for applying, so only --batch asks the question.
        root = real_registry_root
        proc = _run(root, "--skip-scrape", BATCH_CLI="agy")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        recorded = _recorded(root, "orch_args.txt")
        assert "--check-batch" not in recorded
        assert _has(recorded, "orchestrate.py")
