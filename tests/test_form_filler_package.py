"""The flake's form-filler package holds what pipeline/form_runner.py needs, and
nothing of whoever starts it.

`packages.<system>.form-filler` is the one package that runs this repo's own code
rather than a checkout's: only the files `formSource` names go into it. So a module
the runner starts to import, or a dependency added to requirements-forms.txt, works
in every checkout and on every CI leg, and stops only the server's form filler.

Text and plain Python, as in tests/test_ui_package_deps.py, whose reading of
flake.nix this shares: the CI runners have no nix."""

import ast
import json
import os
import re
import shutil
import subprocess
import sys

from pipeline import form_runner
from tests.test_ui_package_deps import ROOT, binding, flake_text, list_names, requirement_names


def _packed() -> set[str]:
    """The files the package is made of, from the checkout's root."""
    return {name.removeprefix("./") for name in list_names(binding("formSource"))}


def _imports(path: str) -> set[str]:
    """This repo's files that one of them imports, wherever in it the import is."""
    names = set()
    for node in ast.walk(ast.parse((ROOT / path).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert not node.level, f"{path} has a relative import, which this does not follow"
            names |= {node.module, *(f"{node.module}.{alias.name}" for alias in node.names)}
    names |= {name.rpartition(".")[0] for name in names}           # a package's own file runs first
    files = {name.replace(".", "/") for name in names if name.split(".")[0] == "pipeline"}
    return {f for name in files for f in (f"{name}.py", f"{name}/__init__.py") if (ROOT / f).is_file()}


def _needed() -> set[str]:
    found, todo = set(), {"pipeline/form_runner.py"}
    while todo:
        found |= todo
        todo = {f for path in todo for f in _imports(path)} - found
    return found | {form_runner.ENGINE.relative_to(ROOT).as_posix()}


def test_the_package_has_the_files_the_runner_needs_and_no_others():
    assert _packed() == _needed()


def test_the_runner_starts_on_those_files_alone(tmp_path):
    """From the root folder, with no variable but where they are, and no installed
    package (-S): Playwright is imported only once there is a job."""
    for name in _packed():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        shutil.copy(ROOT / name, tmp_path / name)
    windows = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "TEMP", "TMP")}
    env = {"PYTHONPATH": str(tmp_path), **(windows if os.name == "nt" else {})}
    ran = subprocess.run([sys.executable, "-P", "-s", "-S", "-m", "pipeline.form_runner"], input="{}\n",
                         capture_output=True, text=True, cwd=tmp_path.anchor, env=env, timeout=30)
    assert ran.stderr == "" and json.loads(ran.stdout.splitlines()[-1])["why"] == "bad_job"


def test_the_python_list_matches_requirements_forms():
    assert list_names(binding("formPythonDeps")) == requirement_names("requirements-forms.txt") == {"playwright"}
    assert re.fullmatch(r"\s*pkgs\.python3\.withPackages\s+formPythonDeps\s*", binding("formPy"))


def test_nothing_of_the_callers_reaches_it():
    program = binding("formPython")
    assert re.search(r"exec \$\{pkgs\.coreutils\}/bin/env -i \\\n", program)
    given = dict(re.findall(r"^\s+([A-Z_]+)=(\S+) \\$", program, re.M))
    # nixpkgs' own Chromium, which gets its security fixes: the one Playwright pins doesn't.
    assert given == {"LANG": "C.UTF-8", "PYTHONPATH": "${formSource}",
                     "PLAYWRIGHT_CHROMIUM_PATH": "${pkgs.chromium}/bin/chromium", "FONTCONFIG_FILE": "${formFonts}"}
    # -P: `python -m` would import a `pipeline` in the working directory first.
    assert re.search(r'\$\{formPy\}/bin/python -P -s "\$@"', program)
    # The runner drops most variables before the browser starts. Without these there
    # is no browser, or a picture of empty boxes for a person to say yes to.
    assert "FONTCONFIG_FILE" in form_runner.own_environment(given, "/tmp/x")


def test_the_fonts_do_not_depend_on_the_machine():
    fonts = binding("formFonts")
    assert re.search(r"impureFontDirectories\s*=\s*\[\s*\]\s*;", fonts)
    assert re.search(r'includes\s*=\s*\[\s*"\$\{pkgs\.fontconfig\.out\}/etc/fonts/conf\.d"\s*\]', fonts)


def test_the_flake_offers_it():
    """nix-config starts `millhand-form-filler`, and its test starts the same Python
    at a made-up employer."""
    program = binding("formFiller")
    assert re.search(r'name\s*=\s*"millhand-form-filler"', program)
    assert "exec ${pkgs.lib.getExe formPython} -m pipeline.form_runner\n" in program
    assert re.search(r"passthru\.python\s*=\s*formPython\s*;", program)
    assert re.search(r"^\s*form-filler\s*=\s*formFiller\s*;", flake_text(), re.M)
