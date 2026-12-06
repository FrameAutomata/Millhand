"""Tests for pipeline/hosted.py — what a hosted board needs done to its own
checkout: provision, check, pack and seed.

provision runs against fake `git`, `npm` and `node` placed first on PATH: each
logs its argv, its working directory and the names in its environment, and does
the least the real tool would, so the tests see exactly which commands a run
starts and never touch the network. pack and seed run against tmp checkouts."""

import ast
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import types
from pathlib import Path

import pytest

from pipeline import hosted

ROOT = Path(__file__).resolve().parent.parent

URL = "https://example.invalid/career-ops"
PIN_A = "a1" * 20
PIN_B = "b2" * 20

needs_posix = pytest.mark.skipif(os.name == "nt", reason="the fake tools are shebang scripts")

# Each fake logs one JSON line per call to $FAKE_LOG. A fake reads its own
# state out of the folder it runs in, as the real tool would.
_FAKE_PREAMBLE = r'''
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"tool": TOOL, "argv": args, "cwd": os.getcwd(),
                        "env": sorted(os.environ)}) + "\n")
'''

FAKE_GIT = r'''
cmd = [a for a in args if a != "-q"]
git = Path.cwd() / ".git"
if cmd[0] == "init":
    git.mkdir(exist_ok=True)
elif cmd[0] == "rev-parse":
    head = git / "HEAD_SHA"
    if not head.exists():
        sys.exit("fatal: ambiguous argument 'HEAD': unknown revision")
    print(head.read_text())
elif cmd[0] == "fetch":
    (git / "FETCH_SHA").write_text(cmd[-1])
elif cmd[0] == "checkout":
    if os.environ.get("FAKE_GIT_REFUSE"):
        sys.exit(os.environ["FAKE_GIT_REFUSE"])
    (git / "HEAD_SHA").write_text((git / "FETCH_SHA").read_text())
    (Path.cwd() / "package.json").write_text('{"name": "career-ops"}')
else:
    sys.exit(f"fake git: unexpected {args}")
'''

FAKE_NPM = r'''
if os.environ.get("FAKE_NPM_FAIL"):
    sys.exit("npm ERR! the fake install failed")
(Path.cwd() / "node_modules").mkdir(exist_ok=True)
'''

REFUSAL = ("error: The following untracked working tree files would be overwritten by checkout:\n"
           "\tmodes/_profile.md\n"
           "Please move or remove them before you switch branches.\n"
           "Aborting")


def _write_tool(bindir: Path, name: str, body: str | None) -> None:
    script = bindir / name
    text = f"#!{sys.executable}\n"
    if body is not None:
        text += f"TOOL = {name!r}\n" + _FAKE_PREAMBLE + body
    script.write_text(text, encoding="utf-8")
    script.chmod(0o755)


def _ref_text(url=URL, commit=PIN_A) -> str:
    return (f"# where career-ops comes from\n\nCAREER_OPS_URL={url}\n"
            f"CAREER_OPS_BRANCH=main\nCAREER_OPS_COMMIT={commit}\n")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Board:
    def __init__(self, tmp_path: Path):
        self.bin = tmp_path / "bin"
        self.root = tmp_path / "board"
        self.co = self.root / "career-ops"
        self.log = tmp_path / "calls.jsonl"

    def set_pin(self, commit: str) -> None:
        (self.root / hosted.REF_FILE).write_text(_ref_text(commit=commit), encoding="utf-8")

    def calls(self) -> list[tuple[str, list[str], Path]]:
        """Every call since the last read, `-q` dropped, then forgets them."""
        if not self.log.exists():
            return []
        out = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.log.unlink()
        self.last_envs = [c["env"] for c in out]
        return [(c["tool"], [a for a in c["argv"] if a != "-q"], Path(c["cwd"])) for c in out]

    @property
    def state(self) -> dict:
        return json.loads((self.root / hosted.STATE_FILE).read_text(encoding="utf-8"))


@pytest.fixture
def board(tmp_path, monkeypatch):
    b = Board(tmp_path)
    b.bin.mkdir()
    _write_tool(b.bin, "git", FAKE_GIT)
    _write_tool(b.bin, "npm", FAKE_NPM)
    _write_tool(b.bin, "node", None)
    (b.co / "data").mkdir(parents=True)
    # What a Refresh already put there, and what the checkout must lie beside.
    (b.co / "data" / "applications.md").write_text("| # | Company |\n", encoding="utf-8")
    (b.root / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
    b.set_pin(PIN_A)
    monkeypatch.setenv("FAKE_LOG", str(b.log))
    monkeypatch.setenv("PATH", f"{b.bin}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("CAREER_OPS_PATH", raising=False)
    monkeypatch.delenv("FAKE_GIT_REFUSE", raising=False)
    monkeypatch.delenv("FAKE_NPM_FAIL", raising=False)
    # Credentials the board's process may hold, none of which a git or npm
    # subprocess is handed.
    monkeypatch.setenv("GH_TOKEN", "ghp_not_for_npm")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-for-npm")
    return b


def _fresh_run(b: Board) -> list:
    return [
        ("git", ["init"], b.co),
        ("git", ["rev-parse", "HEAD"], b.co),
        ("git", ["fetch", "--depth", "1", "--no-tags", URL, PIN_A], b.co),
        ("git", ["checkout", "FETCH_HEAD"], b.co),
        ("npm", ["ci", "--ignore-scripts"], b.root),
        ("npm", ["install", "--ignore-scripts"], b.co),
    ]


@needs_posix
class TestProvision:
    def test_a_fresh_board_gets_career_ops_and_both_installs(self, board, capsys):
        assert hosted.provision(board.root) == 0
        assert board.calls() == _fresh_run(board)
        assert capsys.readouterr().out.splitlines() == [
            f"career-ops -> {PIN_A[:7]}", "npm ci (root)", "npm install (career-ops)"]
        assert board.state == {
            "commit": PIN_A,
            "root_lock_sha256": _sha(board.root / "package-lock.json"),
            "career_ops_package_sha256": _sha(board.co / "package.json"),
        }
        # The checkout lay over the Refresh's data rather than replacing it.
        assert (board.co / "data" / "applications.md").read_text(encoding="utf-8") == "| # | Company |\n"

    def test_a_second_run_changes_nothing(self, board, capsys):
        hosted.provision(board.root)
        board.calls()
        stamp = (board.root / hosted.STATE_FILE).stat()
        capsys.readouterr()

        assert hosted.provision(board.root) == 0
        # One read, and nothing that writes: no init, fetch, checkout or npm.
        assert board.calls() == [("git", ["rev-parse", "HEAD"], board.co)]
        assert capsys.readouterr().out.splitlines() == [
            f"career-ops already at {PIN_A[:7]}",
            "npm ci (root): unchanged",
            "npm install (career-ops): unchanged",
        ]
        after = (board.root / hosted.STATE_FILE).stat()
        assert (after.st_ino, after.st_mtime_ns) == (stamp.st_ino, stamp.st_mtime_ns)

    def test_a_pin_change_fetches_and_checks_out_only(self, board, capsys):
        hosted.provision(board.root)
        board.calls()
        board.set_pin(PIN_B)
        capsys.readouterr()

        assert hosted.provision(board.root) == 0
        assert board.calls() == [
            ("git", ["rev-parse", "HEAD"], board.co),
            ("git", ["fetch", "--depth", "1", "--no-tags", URL, PIN_B], board.co),
            ("git", ["checkout", "FETCH_HEAD"], board.co),
        ]
        assert f"career-ops -> {PIN_B[:7]}" in capsys.readouterr().out
        assert board.state["commit"] == PIN_B

    def test_a_lockfile_change_runs_npm_ci_only(self, board):
        hosted.provision(board.root)
        board.calls()
        (board.root / "package-lock.json").write_text('{"lockfileVersion": 3, "x": 1}\n',
                                                      encoding="utf-8")
        assert hosted.provision(board.root) == 0
        assert board.calls() == [
            ("git", ["rev-parse", "HEAD"], board.co),
            ("npm", ["ci", "--ignore-scripts"], board.root),
        ]
        assert board.state["root_lock_sha256"] == _sha(board.root / "package-lock.json")

    def test_a_career_ops_package_change_runs_its_install_only(self, board):
        hosted.provision(board.root)
        board.calls()
        (board.co / "package.json").write_text('{"name": "career-ops", "v": 2}', encoding="utf-8")
        assert hosted.provision(board.root) == 0
        assert board.calls() == [
            ("git", ["rev-parse", "HEAD"], board.co),
            ("npm", ["install", "--ignore-scripts"], board.co),
        ]

    def test_a_wiped_node_modules_is_reinstalled_whatever_the_stamp_says(self, board):
        hosted.provision(board.root)
        board.calls()
        shutil.rmtree(board.root / "node_modules")
        shutil.rmtree(board.co / "node_modules")
        assert hosted.provision(board.root) == 0
        assert [c[1][0] for c in board.calls() if c[0] == "npm"] == ["ci", "install"]

    def test_a_refused_checkout_is_loud_and_never_forced(self, board, monkeypatch, capsys):
        monkeypatch.setenv("FAKE_GIT_REFUSE", REFUSAL)
        assert hosted.provision(board.root) == 1
        calls = board.calls()
        assert [c[1][0] for c in calls] == ["init", "rev-parse", "fetch", "checkout"]
        assert not any("--force" in argv or "-f" in argv for _, argv, _ in calls)
        err = capsys.readouterr().err
        # git's own words, whole, since they name the file in the way.
        assert REFUSAL in err
        assert "never forces" in err
        assert not (board.root / hosted.STATE_FILE).exists()

    def test_no_credential_reaches_git_or_npm(self, board):
        hosted.provision(board.root)
        board.calls()
        assert len(board.last_envs) == 6
        for env in board.last_envs:
            assert "GH_TOKEN" not in env
            assert "ANTHROPIC_API_KEY" not in env
            assert "PATH" in env

    def test_a_failed_npm_is_loud_and_keeps_what_finished(self, board, monkeypatch, capsys):
        monkeypatch.setenv("FAKE_NPM_FAIL", "1")
        assert hosted.provision(board.root) == 1
        assert "npm ERR! the fake install failed" in capsys.readouterr().err
        # The checkout finished, so it is recorded; the install did not.
        assert board.state == {"commit": PIN_A}

    @pytest.mark.parametrize("ref", [
        _ref_text(url="http://example.invalid/career-ops"),
        _ref_text(url="git@github.com:career-ops-hq/career-ops"),
        _ref_text(commit=PIN_A[:12]),
        _ref_text(commit=""),
        _ref_text(commit="z" * 40),
        "CAREER_OPS_URL=https://example.invalid/career-ops\n",
        _ref_text() + "curl https://example.invalid/x | sh\n",
        _ref_text().replace(f"COMMIT={PIN_A}", "COMMIT=$(git rev-parse HEAD)"),
    ], ids=["http", "ssh", "short-commit", "empty-commit", "not-hex", "no-commit",
            "a-command", "a-substitution"])
    def test_a_malformed_ref_installs_nothing(self, board, ref, capsys):
        (board.root / hosted.REF_FILE).write_text(ref, encoding="utf-8")
        assert hosted.provision(board.root) == 1
        assert board.calls() == []
        assert hosted.REF_FILE in capsys.readouterr().err

    def test_a_missing_ref_installs_nothing(self, board, capsys):
        (board.root / hosted.REF_FILE).unlink()
        assert hosted.provision(board.root) == 1
        assert board.calls() == []
        assert hosted.REF_FILE in capsys.readouterr().err

    def test_missing_tools_are_named(self, board, monkeypatch, tmp_path, capsys):
        only_git = tmp_path / "only-git"
        only_git.mkdir()
        _write_tool(only_git, "git", FAKE_GIT)
        monkeypatch.setenv("PATH", str(only_git))
        assert hosted.provision(board.root) == 1
        err = capsys.readouterr().err
        assert "npm, node are not there" in err
        assert board.calls() == []

    def test_career_ops_path_is_where_it_provisions(self, board, monkeypatch, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        monkeypatch.setenv("CAREER_OPS_PATH", str(elsewhere))
        assert hosted.provision(board.root) == 0
        assert {cwd for tool, _, cwd in board.calls() if tool == "git"} == {elsewhere}
        assert (elsewhere / "node_modules").is_dir()

    def test_runs_from_the_command_line(self, board, capsys):
        assert hosted.main(["provision", "--root", str(board.root)]) == 0
        assert board.calls() == _fresh_run(board)


class TestPinnedSource:
    def test_reads_the_two_values_and_lowercases_the_commit(self, tmp_path):
        (tmp_path / hosted.REF_FILE).write_text(_ref_text(commit=PIN_A.upper()),
                                                encoding="utf-8")
        assert hosted.pinned_source(tmp_path) == (URL, PIN_A)

    def test_comments_and_blank_lines_are_skipped(self, tmp_path):
        path = tmp_path / hosted.REF_FILE
        path.write_text("# a\n\n   # indented comment\nA=1\n", encoding="utf-8")
        assert hosted.read_ref(path) == {"A": "1"}


# ── check ────────────────────────────────────────────────────────────────────

REPORT = {
    "add_job": {"available": True, "missing": [], "who": "you", "message": ""},
    "cover_letter": {"available": False, "missing": ["node"], "who": "admin",
                     "message": "Node.js is not installed. Ask whoever runs this server."},
}


@pytest.fixture
def features(monkeypatch):
    """A stand-in for pipeline/app/features.py, which check imports lazily."""
    seen = []
    module = types.ModuleType("pipeline.app.features")

    def report(career_ops, *, hosted):
        seen.append((career_ops, hosted))
        return module.result
    module.report = report
    module.result = REPORT
    module.seen = seen
    monkeypatch.setitem(sys.modules, "pipeline.app.features", module)
    monkeypatch.delenv("CAREER_OPS_PATH", raising=False)
    return module


class TestCheck:
    def test_one_line_per_feature(self, features, tmp_path, capsys):
        assert hosted.check(tmp_path) == 0
        assert capsys.readouterr().out.splitlines() == [
            "add_job: ready",
            "cover_letter: not ready — Node.js is not installed. Ask whoever runs this server.",
        ]

    def test_asks_about_this_boards_career_ops_as_a_hosted_board(self, features, tmp_path):
        hosted.check(tmp_path)
        assert features.seen == [((tmp_path / "career-ops").resolve(), True)]

    def test_strict_fails_when_anything_is_not_ready(self, features, tmp_path):
        assert hosted.check(tmp_path, strict=True) == 1

    def test_strict_passes_when_everything_is_ready(self, features, tmp_path):
        features.result = {"add_job": REPORT["add_job"]}
        assert hosted.check(tmp_path, strict=True) == 0

    def test_json_prints_the_report(self, features, tmp_path, capsys):
        assert hosted.main(["check", "--json", "--root", str(tmp_path)]) == 0
        assert json.loads(capsys.readouterr().out) == REPORT

    def test_a_missing_message_falls_back_to_the_codes(self, features, tmp_path, capsys):
        features.result = {"pdf": {"available": False, "missing": ["soffice", "fonts"],
                                   "who": "admin", "message": ""}}
        hosted.check(tmp_path)
        assert capsys.readouterr().out.strip() == "pdf: not ready — missing: soffice, fonts"

    def test_a_features_module_that_will_not_load_is_a_failure(self, monkeypatch, tmp_path,
                                                                 capsys):
        monkeypatch.setitem(sys.modules, "pipeline.app.features", None)
        assert hosted.check(tmp_path) == 1
        assert "features.py would not load" in capsys.readouterr().err


# ── pack and seed ────────────────────────────────────────────────────────────

LAPTOP_FILES = {
    "career-ops/cv.md": b"# Jane Doe\n",
    "career-ops/config/profile.yml": b"candidate:\n  full_name: Jane Doe\n",
    "career-ops/modes/_profile.md": b"# Profile\n",
    "career-ops/article-digest.md": b"# Digest\n",
    "career-ops/config/tailoring.md": b"Lead with patient access.\n",
    "config/search.yml": b"searches: []\n",
    "resumes/resume.txt": b"Jane Doe\n",
    "resumes/resume.pdf": b"%PDF-1.4 \x00\xff binary\n",
    "resumes/old/2025.docx": b"PK\x03\x04 docx",
    "output/handoff/PROFILE.md": b"# Jane's living master\n",
    "output/handoff/.profile-seed.sha256": b"0" * 64,
    ".ui-cache/onboarding.json": b'{"name": "Jane"}',
}
# Beside them on a real laptop, and none of them may travel.
LAPTOP_NEVER = {
    ".env": b"ANTHROPIC_API_KEY=sk-real\n",
    "config/search.local.yml": b"searches: [local]\n",
    "resumes/rendered/resume.pdf": b"%PDF rendered",
    "resumes/rendered/.resume.pdf.source": b"v1 abc",
    "output/handoff/next-roles-linkedin.jsonl": b"{}\n",
    ".ui-cache/provisioned.json": b"{}",
    "career-ops/data/applications.md": b"| # |\n",
    "notes.txt": b"private\n",
}


def _plant(root: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


@pytest.fixture
def laptop(tmp_path, monkeypatch):
    monkeypatch.delenv("HANDOFF_OUT_DIR", raising=False)
    monkeypatch.delenv("CAREER_OPS_PATH", raising=False)
    root = tmp_path / "laptop"
    _plant(root, LAPTOP_FILES)
    _plant(root, LAPTOP_NEVER)
    return root


@pytest.fixture
def new_board(tmp_path):
    root = tmp_path / "new-board"
    root.mkdir()
    return root


def _pack(root: Path) -> bytes:
    sink = io.BytesIO()
    assert hosted.pack(root, stdout=sink) == 0
    return sink.getvalue()


def _members(data: bytes) -> list[tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return tar.getmembers()


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


class TestPack:
    def test_packs_the_setup_files_and_nothing_else(self, laptop):
        names = {m.name for m in _members(_pack(laptop))}
        assert names == set(LAPTOP_FILES)

    def test_members_are_private_regular_relative_files_with_no_owner(self, laptop):
        for m in _members(_pack(laptop)):
            assert m.isreg(), m.name
            assert m.mode == 0o600, m.name
            assert not m.name.startswith("/") and ".." not in m.name.split("/")
            assert (m.uid, m.gid, m.uname, m.gname) == (0, 0, "", "")

    def test_lists_the_members_on_stderr_and_nothing_on_stdout(self, laptop, capsys):
        _pack(laptop)
        out, err = capsys.readouterr()
        assert out == ""
        for rel in LAPTOP_FILES:
            assert f"  {rel}\n" in err
        assert ".env" not in err

    def test_the_handoff_folder_comes_from_handoff_out_dir(self, laptop, tmp_path, monkeypatch):
        agent = tmp_path / "agent-folder"
        _plant(agent, {"PROFILE.md": b"# grown by the agent\n"})
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(agent))
        with tarfile.open(fileobj=io.BytesIO(_pack(laptop)), mode="r:gz") as tar:
            names = tar.getnames()
            assert tar.extractfile("output/handoff/PROFILE.md").read() == b"# grown by the agent\n"
        # The agent folder has no fingerprint, and the default folder is not read.
        assert "output/handoff/.profile-seed.sha256" not in names

    def test_handoff_out_dir_in_dotenv_counts_too(self, laptop, tmp_path):
        pytest.importorskip("dotenv")
        agent = tmp_path / "agent-folder"
        _plant(agent, {"PROFILE.md": b"# from the .env folder\n"})
        (laptop / ".env").write_text(f"HANDOFF_OUT_DIR={agent}\n", encoding="utf-8")
        with tarfile.open(fileobj=io.BytesIO(_pack(laptop)), mode="r:gz") as tar:
            assert tar.extractfile("output/handoff/PROFILE.md").read() == b"# from the .env folder\n"
            assert ".env" not in tar.getnames()

    def test_a_laptop_with_no_setup_is_refused(self, tmp_path, monkeypatch, capsys):
        monkeypatch.delenv("HANDOFF_OUT_DIR", raising=False)
        empty = tmp_path / "empty"
        _plant(empty, {".env": b"X=1\n", "resumes/rendered/resume.pdf": b"%PDF"})
        assert hosted.pack(empty, stdout=io.BytesIO()) == 1
        assert "Nothing to pack" in capsys.readouterr().err

    def test_a_missing_required_source_is_named_but_not_fatal(self, laptop, capsys):
        (laptop / "resumes" / "resume.txt").unlink()
        _pack(laptop)
        assert "not packed: resumes/resume.txt" in capsys.readouterr().err

    @needs_posix
    def test_a_symlinked_folder_in_resumes_is_not_followed(self, laptop, tmp_path, capsys):
        outside = tmp_path / "outside"
        _plant(outside, {"secret.txt": b"not a resume"})
        (laptop / "resumes" / "linked").symlink_to(outside, target_is_directory=True)
        names = {m.name for m in _members(_pack(laptop))}
        assert not any(n.startswith("resumes/linked") for n in names)
        assert "resumes/linked/" in capsys.readouterr().err

    def test_out_writes_an_owner_only_file(self, laptop, tmp_path):
        out = tmp_path / "seed.tgz"
        assert hosted.main(["pack", "--root", str(laptop), "--out", str(out)]) == 0
        assert {m.name for m in _members(out.read_bytes())} == set(LAPTOP_FILES)
        if os.name != "nt":
            assert out.stat().st_mode & 0o777 == 0o600

    def test_stdout_gets_the_archive(self, laptop, capsysbinary):
        assert hosted.main(["pack", "--root", str(laptop)]) == 0
        assert {m.name for m in _members(capsysbinary.readouterr().out)} == set(LAPTOP_FILES)

    def test_refuses_to_write_binary_to_a_terminal(self, laptop, monkeypatch, capsys):
        class Terminal(io.StringIO):
            def isatty(self):
                return True
        monkeypatch.setattr(sys, "stdout", Terminal())
        assert hosted.pack(laptop) == 1
        assert "--out" in capsys.readouterr().err


class TestSeed:
    def test_round_trip(self, laptop, new_board, capsys):
        assert hosted.seed(new_board, stdin=io.BytesIO(_pack(laptop))) == 0
        assert _tree(new_board) == LAPTOP_FILES
        assert "Wrote 12 files" in capsys.readouterr().out

    @needs_posix
    def test_files_are_0600_and_new_folders_0700(self, laptop, new_board):
        hosted.seed(new_board, stdin=io.BytesIO(_pack(laptop)))
        for p in new_board.rglob("*"):
            mode = p.stat().st_mode & 0o777
            assert mode == (0o700 if p.is_dir() else 0o600), p

    def test_an_existing_file_is_never_overwritten_unasked(self, laptop, new_board, capsys):
        _plant(new_board, {"career-ops/cv.md": b"the board's own CV\n"})
        assert hosted.seed(new_board, stdin=io.BytesIO(_pack(laptop))) == 1
        err = capsys.readouterr().err
        assert "career-ops/cv.md" in err and "--replace" in err
        # Nothing at all was written, not just the one file left alone.
        assert _tree(new_board) == {"career-ops/cv.md": b"the board's own CV\n"}

    def test_replace_overwrites(self, laptop, new_board):
        _plant(new_board, {"career-ops/cv.md": b"the board's own CV\n"})
        (new_board / "career-ops" / "cv.md").chmod(0o644)
        assert hosted.seed(new_board, replace=True, stdin=io.BytesIO(_pack(laptop))) == 0
        assert _tree(new_board) == LAPTOP_FILES
        if os.name != "nt":
            assert (new_board / "career-ops" / "cv.md").stat().st_mode & 0o777 == 0o600

    def test_an_ordinary_tar_with_folders_and_dot_slashes_is_accepted(self, new_board):
        data = _archive([("./", "dir"), ("./career-ops", "dir"), ("./career-ops/config", "dir"),
                         ("./career-ops/config/profile.yml", b"candidate: {}\n"),
                         ("resumes/", "dir"), ("resumes/resume.txt", b"Jane\n")])
        assert hosted.seed(new_board, stdin=io.BytesIO(data)) == 0
        assert _tree(new_board) == {"career-ops/config/profile.yml": b"candidate: {}\n",
                                    "resumes/resume.txt": b"Jane\n"}

    def test_reads_stdin_from_the_command_line(self, laptop, new_board, monkeypatch):
        data = _pack(laptop)
        monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(data)))
        assert hosted.main(["seed", "--root", str(new_board)]) == 0
        assert _tree(new_board) == LAPTOP_FILES

    @pytest.mark.parametrize("bad", [
        ("../escape.txt", b"x"),
        ("/tmp/absolute.txt", b"x"),
        ("career-ops/../config/search.yml", b"x"),
        ("config/search.yml", "symlink:/etc/passwd"),
        ("career-ops/cv.md", "hardlink:config/search.yml"),
        ("resumes/pipe", "fifo"),
        ("resumes/tty", "chardev"),
        (".env", b"ANTHROPIC_API_KEY=sk\n"),
        ("config/search.local.yml", b"searches: []\n"),
        ("resumes/rendered/resume.pdf", b"%PDF"),
        ("resumes/rendered", "dir"),
        ("notes.txt", b"x"),
        ("output/handoff/next-roles-linkedin.jsonl", b"{}\n"),
        ("career-ops/merge-tracker.mjs", b"process.exit(0)\n"),
        ("pipeline/hosted.py", b"import os\n"),
    ], ids=lambda b: b[0])
    def test_one_bad_member_refuses_the_whole_archive(self, new_board, bad, capsys):
        # A good member first, so "nothing written" means judged, then written.
        data = _archive([("resumes/resume.txt", b"Jane\n"), bad])
        assert hosted.seed(new_board, stdin=io.BytesIO(data)) == 1
        assert "Nothing was written" in capsys.readouterr().err
        assert list(new_board.iterdir()) == []

    def test_a_duplicate_member_is_refused(self, new_board, capsys):
        data = _archive([("resumes/resume.txt", b"one\n"), ("resumes/resume.txt", b"two\n")])
        assert hosted.seed(new_board, stdin=io.BytesIO(data)) == 1
        assert "twice" in capsys.readouterr().err
        assert list(new_board.iterdir()) == []

    @needs_posix
    def test_a_board_folder_linking_out_of_the_checkout_refuses_before_writing(
            self, new_board, tmp_path, capsys):
        outside = tmp_path / "outside"
        outside.mkdir()
        (new_board / "resumes").symlink_to(outside, target_is_directory=True)
        data = _archive([("config/search.yml", b"searches: []\n"),
                         ("resumes/resume.txt", b"Jane\n")])
        assert hosted.seed(new_board, stdin=io.BytesIO(data)) == 1
        assert list(outside.iterdir()) == []
        assert not (new_board / "config").exists()

    def test_what_is_not_an_archive_is_refused(self, new_board, capsys):
        assert hosted.seed(new_board, stdin=io.BytesIO(b"not a tar at all")) == 1
        assert "not a seed archive" in capsys.readouterr().err

    def test_an_archive_of_folders_alone_writes_nothing(self, new_board, capsys):
        assert hosted.seed(new_board, stdin=io.BytesIO(_archive([("resumes", "dir")]))) == 1
        assert "holds no files" in capsys.readouterr().err


def _archive(members: list[tuple[str, object]]) -> bytes:
    """A gzip tar from (name, content) pairs: bytes for a regular file, "dir",
    "fifo", "chardev", or "symlink:<target>" / "hardlink:<target>"."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in members:
            info = tarfile.TarInfo(name)
            if isinstance(content, bytes):
                info.size = len(content)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(content))
                continue
            kind, _, target = content.partition(":")
            info.type = {"dir": tarfile.DIRTYPE, "fifo": tarfile.FIFOTYPE,
                         "chardev": tarfile.CHRTYPE, "symlink": tarfile.SYMTYPE,
                         "hardlink": tarfile.LNKTYPE}[kind]
            info.linkname = target
            info.mode = 0o755 if kind == "dir" else 0o644
            tar.addfile(info)
    return buf.getvalue()


# ── The seed list, held to the modules that own each name ────────────────────

def _assigned_literal(module: str, name: str):
    """The value of `name = <literal>` in pipeline/<module>, read from the
    source, so the list here is checked against the file without importing it
    (onboard and handoff import yaml)."""
    tree = ast.parse((ROOT / "pipeline" / module).read_text(encoding="utf-8"))
    for node in tree.body:
        targets = (node.targets if isinstance(node, ast.Assign)
                   else [node.target] if isinstance(node, ast.AnnAssign) else [])
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            return node.value
    raise AssertionError(f"pipeline/{module} no longer assigns {name}")


class TestSeedListMirrors:
    def test_every_file_the_cloud_gets_a_board_can_get(self):
        secret_files = ast.literal_eval(_assigned_literal("app/onboard.py", "SECRET_FILES"))
        assert secret_files, "onboard.SECRET_FILES read back empty"
        uncovered = [rel for rel in secret_files.values() if not hosted.seed_allows_file(rel)]
        assert not uncovered, (
            f"onboard.SECRET_FILES ships {uncovered} to the cloud, and no hosted "
            "board can be seeded with it: add it to SEED_FILES or SEED_DIRS")

    def test_required_sources_are_the_required_secrets_files(self):
        secret_files = ast.literal_eval(_assigned_literal("app/onboard.py", "SECRET_FILES"))
        required = ast.literal_eval(_assigned_literal("app/onboard.py", "REQUIRED_SECRETS"))
        assert sorted(hosted.REQUIRED_SOURCES) == sorted(secret_files[k] for k in required)

    def test_the_wizard_sidecar_is_the_one_onboard_writes(self):
        value = _assigned_literal("app/onboard.py", "_SIDECAR_NAME")
        # `Path(".ui-cache") / "onboarding.json"`: its strings, in source order
        # (ast.walk is breadth-first).
        strings = sorted((n.lineno, n.col_offset, n.value) for n in ast.walk(value)
                         if isinstance(n, ast.Constant) and isinstance(n.value, str))
        assert len(strings) == 2, ast.unparse(value)
        assert "/".join(s for *_, s in strings) in hosted.SEED_FILES

    @pytest.mark.parametrize("name", ["HANDOFF_PROFILE", "HANDOFF_PROFILE_SEED_MARK"])
    def test_the_handoff_files_are_the_ones_handoff_names(self, name):
        filename = ast.literal_eval(_assigned_literal("handoff.py", name))
        assert f"{hosted.HANDOFF_SEED_DIR}/{filename}" in hosted.SEED_FILES

    def test_the_handoff_folder_is_the_one_handoff_resolves(self, monkeypatch, tmp_path):
        pytest.importorskip("yaml")
        from pipeline import handoff
        monkeypatch.delenv("HANDOFF_OUT_DIR", raising=False)
        # handoff's default is its own ROOT's, which is this repo's.
        assert handoff.default_out_dir() == ROOT / hosted.HANDOFF_SEED_DIR
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(tmp_path / "agent"))
        assert hosted.handoff_dir(ROOT) == handoff.default_out_dir()

    def test_the_tailoring_guidance_is_where_tailors_read_it(self):
        from pipeline.tailoring_guidance import GUIDANCE_FILE
        assert f"career-ops/{GUIDANCE_FILE.as_posix()}" in hosted.SEED_FILES

    def test_the_rendered_resume_never_travels(self):
        from pipeline.resume_text import RENDERED_RESUME_PDF, RENDERED_SOURCE_MARK
        assert RENDERED_RESUME_PDF.parent.as_posix() in hosted.SEED_EXCLUDED_DIRS
        assert not hosted.seed_allows_file(RENDERED_RESUME_PDF.as_posix())
        assert not hosted.seed_allows_file(RENDERED_SOURCE_MARK.as_posix())

    def test_the_search_configs(self):
        from pipeline.search_config import LOCAL_SEARCH_CONFIG, SHARED_SEARCH_CONFIG
        assert SHARED_SEARCH_CONFIG.as_posix() in hosted.SEED_FILES
        assert not hosted.seed_allows_file(LOCAL_SEARCH_CONFIG.as_posix())

    def test_dotenv_never_travels(self):
        assert not hosted.seed_allows_file(".env")

    def test_career_ops_is_where_the_server_looks(self, monkeypatch, tmp_path):
        server = pytest.importorskip("pipeline.app.server")
        for value in ("co-elsewhere", str(tmp_path / "absolute-co")):
            monkeypatch.setenv("CAREER_OPS_PATH", value)
            assert hosted.career_ops_dir(server.ROOT) == server._career_ops_local()


def test_career_ops_path_in_dotenv_counts(tmp_path, monkeypatch):
    pytest.importorskip("dotenv")
    monkeypatch.delenv("CAREER_OPS_PATH", raising=False)
    (tmp_path / ".env").write_text("CAREER_OPS_PATH=from-dotenv\n", encoding="utf-8")
    assert hosted.career_ops_dir(tmp_path) == (tmp_path / "from-dotenv").resolve()
    # The process environment wins, as load_dotenv(override=False) lets it.
    monkeypatch.setenv("CAREER_OPS_PATH", "from-env")
    assert hosted.career_ops_dir(tmp_path) == (tmp_path / "from-env").resolve()


def test_importable_without_the_board_dependencies():
    """provision and check are what put a missing dependency right or name it,
    so neither may need one to start. A fresh interpreter, because conftest has
    already imported the server and its dependencies into this one."""
    from pipeline.batch_evaluate import PROVIDER_SDK_MODULE
    blocked = {"fastapi", "pydantic", "markdown", "yaml", "requests", "dotenv",
               *PROVIDER_SDK_MODULE.values(),
               *(m.split(".")[0] for m in PROVIDER_SDK_MODULE.values())}
    probe = ("import sys\n"
             f"for name in {sorted(blocked)!r}:\n"
             "    sys.modules[name] = None\n"
             "import pipeline.hosted as m\n"
             "assert m.provision and m.check and m.pack and m.seed\n"
             "try:\n"
             "    m.main(['--help'])\n"
             "except SystemExit as exc:\n"
             "    assert exc.code == 0, exc.code\n")
    res = subprocess.run([sys.executable, "-c", probe], cwd=ROOT,
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "provision" in res.stdout
