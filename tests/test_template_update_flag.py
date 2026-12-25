"""Drift guard: the unrelated-histories flag exists in three places.

A copy made with "Use this template" starts a fresh root commit, so it shares no
ancestor with the template and a bare `git merge` refuses. Every update path
therefore needs --allow-unrelated-histories, and there are three of them, in
three languages, none able to import the others:

  * pipeline/app/self_update.py   — the UI's ⬆ Update button
  * .github/workflows/update-from-template.yml — the dispatch-only cloud path
  * README.md                     — the copy-pasteable manual path, and the
                                    fallback the other two point at on failure

That is the same unavoidable-mirror shape as sites.py <-> setup-profile.mjs
<-> search.example.yml, which this repo guards with a test rather than a
convention. Without this, the README silently kept handing users the command
that fails, months after the code stopped failing.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.conftest import BASH, needs_bash

ROOT = Path(__file__).resolve().parent.parent
FLAG = "--allow-unrelated-histories"


def test_self_update_passes_the_flag():
    src = (ROOT / "pipeline" / "app" / "self_update.py").read_text(encoding="utf-8")
    assert FLAG in src, "the UI's Update button would refuse a copy's first merge"


def test_setup_leaves_the_lockfile_alone():
    """setup.sh runs `npm install`, which rewrites a tracked package-lock.json
    whose root entry disagrees with package.json, and the Update button then
    refuses the changed clone until the file is put back (#236)."""
    pkg = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "package-lock.json").read_text(encoding="utf-8"))
    for field in ("name", "version", "dependencies", "engines"):
        assert lock["packages"][""][field] == pkg[field], field


def _merge_invocations(text: str) -> list[str]:
    """Lines that actually RUN `git merge`. Excludes comments (both files
    discuss the merge in prose right next to it) and `--abort`, which is the
    cleanup path and takes no flag."""
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#") or "--abort" in line:
            continue
        if re.search(r"(^|\s|`)git merge\b", line):
            out.append(line)
    return out


def test_workflow_passes_the_flag():
    wf = (ROOT / ".github" / "workflows" / "update-from-template.yml").read_text(encoding="utf-8")
    lines = _merge_invocations(wf)
    assert lines, "no git merge in update-from-template.yml"
    assert all(FLAG in l for l in lines), lines


def test_readme_documents_the_flag():
    rd = (ROOT / "README.md").read_text(encoding="utf-8")
    lines = _merge_invocations(rd)
    assert lines, "README no longer shows the manual merge"
    assert all(FLAG in l for l in lines), lines


def _update_doc() -> dict:
    return yaml.safe_load(
        (ROOT / ".github" / "workflows" / "update-from-template.yml").read_text(encoding="utf-8"))


def _git(repo: Path, env: dict, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


@needs_bash
@pytest.mark.skipif(sys.platform == "win32", reason="the step runs on ubuntu-latest only")
class TestWorkflowFilesNeedTheToken:
    """GitHub refuses the whole push when the run's own token pushes a change to
    a workflow file, so one such change froze every later weekly update behind
    git's raw rejection (#202). These run the real step's script on local
    repositories, with the template's URL pointed at one of them."""

    WORKFLOW = ".github/workflows/daily-pipeline.yml"
    OTHER_WORKFLOW = ".github/workflows/tests.yml"

    @pytest.fixture
    def update(self, tmp_path):
        template, origin = tmp_path / "template", tmp_path / "origin.git"
        config = tmp_path / "gitconfig"
        config.write_text(
            "[user]\n name = t\n email = t@example.com\n[init]\n defaultBranch = main\n"
            f'[url "{template.as_posix()}"]\n'
            " insteadOf = https://github.com/FrameAutomata/Millhand.git\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env |= {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0"}

        def commit(*names):
            for name in names:
                path = template / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as f:
                    f.write("x\n")
            _git(template, env, "add", "-A")
            _git(template, env, "commit", "-qm", "change")

        subprocess.run(["git", "init", "-q", str(template)], env=env, check=True)
        commit("app.py", self.WORKFLOW)
        _git(tmp_path, env, "clone", "-q", "--bare", str(template), str(origin))

        script = tmp_path / "step.sh"
        script.write_text(_update_doc()["jobs"]["update"]["steps"][-1]["run"], encoding="utf-8")

        def run(*changed, token=False):
            """(the step's result, whether it moved origin's main), in the fresh
            checkout every run gets."""
            if changed:
                commit(*changed)
            before = _git(origin, env, "rev-parse", "main")
            copy = tmp_path / before
            _git(tmp_path, env, "clone", "-q", str(origin), str(copy))
            result = subprocess.run([BASH, "-e", str(script)], cwd=copy, capture_output=True,
                                    text=True, env=env | {"HAS_UPDATE_TOKEN": str(token).lower()})
            return result, _git(origin, env, "rev-parse", "main") != before
        return run

    def test_without_the_token_a_workflow_change_stops_before_the_push(self, update):
        result, landed = update("app.py", self.WORKFLOW, self.OTHER_WORKFLOW)
        assert not landed, "pushed a workflow change GitHub refuses from the run's own token"
        assert result.returncode == 1
        errors = [l for l in result.stdout.splitlines() if l.startswith("::error::")]
        assert len(errors) == 1, result.stdout
        # GitHub shows an ::error:: only up to its first line break, so the files
        # share the line with what to do.
        assert f"{self.WORKFLOW}, {self.OTHER_WORKFLOW}, " in errors[0]
        assert "app.py" not in errors[0]
        assert "from your computer" in errors[0] and "TEMPLATE_UPDATE_TOKEN" in errors[0]
        section = re.search(r"README has the steps for both under '(.+)'", errors[0])[1]
        assert f"### {section}\n" in (ROOT / "README.md").read_text(encoding="utf-8")

    def test_without_the_token_any_other_change_is_pushed(self, update):
        result, landed = update("app.py")
        assert result.returncode == 0, result.stderr
        assert landed

    def test_with_the_token_a_workflow_change_is_pushed(self, update):
        result, landed = update("app.py", self.WORKFLOW, token=True)
        assert result.returncode == 0, result.stderr
        assert landed

    def test_nothing_new_is_no_failure(self, update):
        update(self.WORKFLOW, token=True)
        result, landed = update()
        assert result.returncode == 0, result.stderr
        assert not landed

    def test_the_secret_is_optional_and_never_reaches_the_script(self):
        """Checkout keeps the token the push signs in with, falling back to the
        run's own; the script is told only whether the secret is set."""
        checkout, merge = _update_doc()["jobs"]["update"]["steps"]
        assert checkout["with"]["token"] == "${{ secrets.TEMPLATE_UPDATE_TOKEN || github.token }}"
        assert merge["env"] == {"HAS_UPDATE_TOKEN": "${{ secrets.TEMPLATE_UPDATE_TOKEN != '' }}"}


def test_scheduled_runs_are_var_gated():
    """The weekly schedule is opt-in: a merge lands in the copy's history
    unasked, so a SCHEDULED run proceeds only when the repository variable
    AUTO_UPDATE_FROM_TEMPLATE is 'true' (the wizard's "Keep my copy updated
    weekly" box), while a dispatch always does — and the template never
    self-updates. PyYAML resolves the bare key `on` to True (YAML 1.1), hence
    the double lookup."""
    doc = _update_doc()
    triggers = doc.get("on", doc.get(True))
    assert "workflow_dispatch" in triggers
    assert [s["cron"] for s in triggers["schedule"]] == ["0 4 * * 1"]

    cond = " ".join(str(doc["jobs"]["update"]["if"]).split())
    assert "github.repository != 'FrameAutomata/Millhand'" in cond
    assert re.search(r"github\.event_name\s*==\s*'workflow_dispatch'\s*\|\|\s*"
                     r"vars\.AUTO_UPDATE_FROM_TEMPLATE\s*==\s*'true'", cond), cond
    # The gate is AND-ed with the self-skip, so a dispatch on the template
    # still skips; the `(a || b)` half must be parenthesized for that to hold.
    assert re.search(r"&&\s*\(.*\|\|.*\)", cond), cond
