"""The flake's board package and requirements-board.txt must name the same deps.

`packages.<system>.board` is what a homelab runs each person's board from: the
UI plus what its AI features need on the server. The failure is the UI
package's one level up — an AI route grows a dependency, it lands in
requirements-board.txt (or in nothing at all), every developer and CI leg stays
green because their venv carries the whole pipeline, and only the hosted board
breaks, in front of someone who cannot read a traceback. So the Nix list is
held to the file, and the board's environment is held to being the UI's list
PLUS that file rather than a copy of the UI's, which would drift the first time
a UI dependency was added to one and not the other.

Pure text inspection, as in tests/test_ui_package_deps.py, whose reading of
flake.nix this shares: the CI runners have no nix.
"""

import re

from tests.test_ui_package_deps import ROOT, _flake_packages, binding, flake_text, list_names, requirement_names

# A board never scrapes, so the scraping stack is weight on the server with
# nothing to call it — and yake has no nixpkgs attribute, so naming it would
# stop the package building at all.
_SCRAPING = {"python-jobspy", "jobspy", "yake", "pandas", "numpy", "plyer"}


def _board_requirements() -> set[str]:
    return requirement_names("requirements-board.txt")


def _board_packages() -> set[str]:
    return list_names(binding("boardPythonDeps"))


def _runtime_inputs(name: str) -> list[str]:
    inputs = re.search(r"runtimeInputs\s*=\s*\[(.*?)\]", binding(name), re.S)
    assert inputs, f"`{name}` in flake.nix has no runtimeInputs list"
    return re.sub(r"#.*", "", inputs.group(1)).split()


def test_the_board_list_matches_requirements_board():
    assert _board_packages() == _board_requirements()


def test_requirements_board_builds_on_the_ui_file():
    """pip's half of the same layering: installing requirements-board.txt
    alone must give the whole board, as the Nix env does."""
    text = (ROOT / "requirements-board.txt").read_text(encoding="utf-8")
    lines = [ln.split("#", 1)[0].strip() for ln in text.splitlines()]
    assert "-r requirements-ui.txt" in lines


def test_the_board_env_is_built_on_the_ui_list():
    assert re.fullmatch(
        r"\s*pkgs\.python3\.withPackages\s*\(\s*ps:\s*uiPythonDeps\s+ps\s*\+\+\s*boardPythonDeps\s+ps\s*\)\s*",
        binding("boardPy"),
    ), "the board's Python env should be uiPythonDeps ++ boardPythonDeps"
    copied = _board_packages() & (_flake_packages() | requirement_names("requirements-ui.txt"))
    assert not copied, f"{sorted(copied)} come from the ui list; do not restate them for the board"


def test_the_board_carries_no_scraping_stack():
    for names in (_board_packages(), _board_requirements()):
        assert not names & _SCRAPING, f"a board never scrapes: {sorted(names & _SCRAPING)}"


def test_the_board_programs_have_its_tools():
    """gh and git as for the ui package; Node for career-ops' merge-tracker
    and the provisioning npm runs; LibreOffice for the résumé PDF."""
    inputs = _runtime_inputs("boardProgram")
    assert "boardPy" in inputs
    for tool in ("pkgs.gh", "pkgs.git", "pkgs.libreoffice"):
        assert tool in inputs, f"the board package should carry {tool}"
    assert any(re.fullmatch(r"pkgs\.nodejs(_\d+)?", i) for i in inputs), "the board package should carry a nodejs"


def test_the_board_node_is_the_dev_shells():
    """Developers test career-ops' npm side against the dev shell's Node; a
    board that provisions on another major is running something nobody ran."""
    board = [i for i in _runtime_inputs("boardProgram") if i.startswith("pkgs.nodejs")]
    dev_shell = flake_text().split("devShells = forAllSystems", 1)[1]
    shell = re.findall(r"^\s*(nodejs(?:_\d+)?)\b", dev_shell, re.M)
    assert board and shell and board[0] == f"pkgs.{shell[0]}"


def test_both_programs_share_the_one_wrapper():
    joined = binding("board")
    assert re.search(r'boardProgram\s+"millhand-board"\s+"uvicorn pipeline\.app\.server:app"', joined)
    assert re.search(r'boardProgram\s+"millhand-hosted"\s+"pipeline\.hosted"', joined)
    assert re.search(r'boardProgram\s+"millhand-packets"\s+"pipeline\.packets"', joined)
    assert re.search(r'mainProgram\s*=\s*"millhand-board"', joined)


def test_arial_resolves_to_a_metric_twin():
    """resume_render asks for Arial and the one-page fit measures the PDF, so a
    substitute with other metrics changes the page count. makeFontsConf drops
    fontconfig's stock conf.d, where the Arial alias lives, unless it is
    included again; and the wrapper must not override a host's own config."""
    fonts = binding("fontsConf")
    assert "pkgs.liberation_ttf" in fonts
    assert re.search(r'includes\s*=\s*\[\s*"\$\{pkgs\.fontconfig\.out\}/etc/fonts/conf\.d"\s*\]', fonts)
    assert "FONTCONFIG_FILE=\"''${FONTCONFIG_FILE:-${fontsConf}}\"" in binding("boardProgram")


def test_the_ui_package_stays_the_default():
    outputs = re.search(r"\bin\s*\{(.*?)\}\s*\);", flake_text().split("packages = forAllSystems", 1)[1], re.S)
    assert outputs
    inherited = re.search(r"inherit\s+([\w\s]+);", outputs.group(1))
    assert inherited and {"ui", "board"} <= set(inherited.group(1).split())
    assert re.search(r"default\s*=\s*ui\s*;", outputs.group(1))


def test_the_guard_is_reading_something():
    """A parse that returned an empty set would pass the equality forever."""
    assert len(_board_requirements()) >= 5
    assert {"anthropic", "google-genai", "openai"} <= _board_packages()
