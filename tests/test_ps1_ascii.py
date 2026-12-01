"""Every PowerShell script keeps its code ASCII, so Windows PowerShell 5.1 can parse it (#189).

Windows PowerShell 5.1, the powershell.exe that ships with Windows, reads a
script saved without a BOM in the system ANSI code page (cp1252 on an English
install). An em dash is E2 80 94 in UTF-8, and cp1252 decodes the last of those
bytes as U+201D, a closing curly quote, which PowerShell's tokenizer accepts as
a double quote. So `Write-Host "Next — finish setup"` closes its string at the
dash and the rest of the line is parsed as code: `.\\setup.ps1`, the first
command the README gives a Windows user, failed to parse before a line of it ran.
PowerShell 7 (pwsh) reads UTF-8 and never saw it.

The rule is ASCII on every line that is not a whole-line comment. A BOM would
also fix it, but editors and git round-trips drop BOMs without a word, and ASCII
survives both. A non-ASCII character inside a comment decodes to a stray
character in the comment and is harmless, which is why comment lines are
exempt; a trailing comment after code is not exempted, which errs strict.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# The scripts the README and QUICKSTART tell a Windows user to run. Named so a
# glob that matched nothing (a rename, a move into a folder) fails rather than
# passing over zero files.
EXPECTED_SCRIPTS = {"setup.ps1", "run.ps1", "run-ui.ps1"}


def non_ascii_code_lines(text: str) -> list[tuple[int, str]]:
    """(line number, line) for each non-comment line holding a non-ASCII character."""
    return [
        (n, line)
        for n, line in enumerate(text.splitlines(), start=1)
        if not line.lstrip().startswith("#") and not line.isascii()
    ]


def test_the_scripts_are_all_found():
    found = {p.name for p in REPO_ROOT.glob("*.ps1")}
    assert EXPECTED_SCRIPTS <= found, f"missing: {sorted(EXPECTED_SCRIPTS - found)}"


def test_every_code_line_is_ascii():
    offenders = []
    for script in sorted(REPO_ROOT.glob("*.ps1")):
        text = script.read_text(encoding="utf-8-sig")
        offenders += [f"{script.name}:{n}: {line.strip()}"
                      for n, line in non_ascii_code_lines(text)]
    assert not offenders, (
        "Windows PowerShell 5.1 decodes these lines in the ANSI code page, where a "
        "dash or curly quote can end a string early (#189). Use ASCII (- for a "
        "dash, ' and \" for quotes):\n  " + "\n  ".join(offenders))


def test_the_rule_catches_the_line_that_broke():
    broken = 'Write-Host "Next — finish setup in your browser:"'
    assert non_ascii_code_lines(broken) == [(1, broken)]


def test_comments_and_ascii_code_pass():
    text = "# a comment can say — freely\n    # so can an indented one —\nWrite-Host \"Next - go\""
    assert non_ascii_code_lines(text) == []
