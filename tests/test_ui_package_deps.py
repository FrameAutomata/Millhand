"""The flake's UI package and requirements-ui.txt must name the same deps.

Two statements of one dependency set, in two languages, with nothing else
keeping them in sync — the shape CLAUDE.md keeps calling "a copy of a file that
sits on disk is a bug with a delay on it", and which `sites.py`, `.env.example`
and the agent-CLI registry all carry a guard for.

The failure this catches is specific and nasty: a UI route grows a dependency,
someone adds it to `requirements-ui.txt` — the file the install instructions
name and the one `run-ui.sh`'s pip fallback reads — and every developer and
every CI leg stays green. Only the HOSTED instance breaks, at import, and that
is the one with non-technical users on it.

Pure text inspection, so it runs wherever pytest does: the CI runners have no
nix, and reading the list out of flake.nix as text needs none. The board
package's guard (tests/test_board_package_deps.py) reads flake.nix through the
helpers here, so there is one reading of it.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# `uvicorn[standard]` on the pip side is `ps.uvicorn.optional-dependencies.standard`
# on the nix side. Neither spells out the six members, and neither should.
_EXTRA = "optional-dependencies.standard"


def requirement_names(filename: str) -> set[str]:
    """The distribution names a requirements file lists itself — an `-r`
    include is the included file's to answer for, not this one's."""
    out = set()
    for line in (ROOT / filename).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            out.add(re.split(r"[\[<>=!;]", line, 1)[0].strip().lower())
    return out


def _requirements() -> set[str]:
    return requirement_names("requirements-ui.txt")


def flake_text() -> str:
    return (ROOT / "flake.nix").read_text(encoding="utf-8")


def _indented_string_end(text: str, i: int) -> int:
    """Index just past the `''` string opening at `i`. `'''`, `''$` and `''\\`
    are Nix's escapes inside one, not its end."""
    j = i + 2
    while True:
        k = text.index("''", j)
        after = text[k + 2:k + 3]
        if after in ("'", "$"):
            j = k + 3
        elif after == "\\":
            j = k + 4
        else:
            return k + 2


def binding(name: str) -> str:
    """The right-hand side of `name = …;` in flake.nix.

    A binding ends at the first `;` outside brackets, strings and comments that
    is not the `;` of a `with ps;`. Cutting at a fixed token instead (the first
    `);`) was right for one layout and wrong for the next, and a guard that
    reads the wrong span passes while checking nothing."""
    text = flake_text()
    m = re.search(rf"^\s*{re.escape(name)}\s*=(?!=)", text, re.M)
    assert m, f"flake.nix has no `{name} =` binding"
    start = i = m.end()
    depth = 0
    while i < len(text):
        c = text[i]
        if c == "#":
            i = text.find("\n", i)
            i = len(text) if i < 0 else i
            continue
        if text.startswith("/*", i):
            i = text.index("*/", i) + 2
            continue
        if text.startswith("''", i):
            i = _indented_string_end(text, i)
            continue
        if c == '"':
            i += 1
            while text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == ";" and depth == 0 and not re.search(r"\bwith\s+[\w.]+\s*$", text[start:i]):
            return text[start:i]
        i += 1
    raise AssertionError(f"`{name} =` in flake.nix never ends")


def list_names(block: str) -> set[str]:
    """The attribute names in the one `[ … ]` list of a binding."""
    block = re.sub(r"#.*", "", block)
    lists = re.findall(r"\[(.*?)\]", block, re.S)
    assert len(lists) == 1, f"expected one list, found {len(lists)}: {block!r}"
    return {n.strip().lower() for n in lists[0].split() if n.strip()}


def _flake_block() -> str:
    """The ui package's Python dependency list."""
    return binding("uiPythonDeps")


def _flake_packages() -> set[str]:
    block = _flake_block()
    names = list_names(block)
    if _EXTRA in block:
        names.add("uvicorn")
    return names


def test_the_two_dependency_lists_agree():
    assert _flake_packages() == _requirements()


def test_the_ui_package_runs_on_that_list():
    """The list is only worth guarding while the package uses it: a second
    list built beside it would leave this guard reading a dead binding."""
    assert re.fullmatch(r"\s*pkgs\.python3\.withPackages\s+uiPythonDeps\s*", binding("py"))
    inputs = re.search(r"runtimeInputs\s*=\s*\[(.*?)\]", binding("ui"), re.S)
    assert inputs and "py" in inputs.group(1).split()


def test_the_uvicorn_extra_is_not_spelled_out():
    """Its six members are data nixpkgs already ships. Listing them by hand
    froze today's answer and made each read as an independent decision."""
    block = _flake_block()
    assert _EXTRA in block, "the flake should take uvicorn's `standard` extra, not its members"
    for member in ("httptools", "uvloop", "websockets", "watchfiles", "python-dotenv"):
        assert member not in block, f"{member} comes with [standard]; do not list it"


def test_the_guard_is_reading_something():
    """A parse that silently returned an empty set would pass the first test
    forever."""
    assert len(_requirements()) >= 4
    assert "fastapi" in _flake_packages() and "uvicorn" in _flake_packages()


# What a triage-only board lacks: requirements-board.txt's own additions over
# the UI's list (less pyyaml and python-dotenv, which uvicorn[standard] brings),
# and the scraping stack, by the module each installs.
_NOT_ON_A_UI_BOARD = ("docx", "pdfplumber", "odf", "requests", "urllib3", "anthropic",
                      "openai", "google", "jobspy", "yake", "pandas")


def test_the_server_starts_on_that_list():
    """Agreeing lists prove nothing if the server imports past them: the apply
    kit's import reached python-docx through the résumé build at module
    scope, so `uvicorn pipeline.app.server:app` died at startup on this
    package while every list check stayed green. A fresh interpreter, because
    this one has all of it loaded; dotenv is blocked too, which the server
    tolerates, so the probe never reads this checkout's .env."""
    import subprocess
    import sys
    probe = ("import sys\n"
             f"for m in {_NOT_ON_A_UI_BOARD + ('dotenv',)!r}:\n"
             "    sys.modules[m] = None\n"
             "import pipeline.app.server, pipeline.apply_kit, pipeline.handoff\n")
    res = subprocess.run([sys.executable, "-c", probe], cwd=ROOT,
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
