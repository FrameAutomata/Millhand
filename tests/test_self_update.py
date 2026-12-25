"""Tests for pipeline/app/self_update.py — the template self-update logic.

update_available(): do the user's cloud copy and the clone running the UI both
contain the template's latest main commit? (template-copies aren't forks, so we
check commit membership rather than a cross-repo compare.)

apply_update(): brings the clone level with its cloud copy, merges the template
and pushes. It runs here on real repositories in tmp_path (a template, a copy of
it, a clone of that copy), because what broke it was git's own behaviour: a push
git refuses, a merge it won't commit without a name and email. gh is always
faked, and no test may reach the real checkout's git state.
"""

import os
import subprocess

import pytest

from pipeline.app import self_update
from pipeline.app import gh


def _git(repo, *args):
    """Run git as the test itself, with an identity the code under test never sees."""
    cp = subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test",
                         "-c", "user.email=test@example.com", *args],
                        capture_output=True, text=True, encoding="utf-8")
    assert cp.returncode == 0, f"git {args}: {cp.stdout}{cp.stderr}"
    return cp.stdout.strip()


def _commit(repo, files, message="change"):
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "--", *files)
    _git(repo, "commit", "-qm", message)


def _contains(repo, sha, ref="main"):
    return sha in _git(repo, "rev-list", ref).split()


class Copy:
    """A template, someone's copy of it on "GitHub" (a bare repository), and the
    clone of that copy running the UI. The copy starts from a root commit of its
    own, as "Use this template" makes it; unless it is `fresh`, it has already
    taken one update, so it shares history with the template."""

    def __init__(self, root, fresh=False):
        self.root = root
        self.template = root / "template"
        files = {"app.py": "one\n", "lib.py": "a\nb\nc\nd\ne\n", "package-lock.json": "{}\n"}
        seed = root / "seed"
        for repo, message in ((self.template, "Template"), (seed, "Initial commit")):
            _git(root, "init", "-q", "-b", "main", str(repo))
            _commit(repo, files, message)
        if not fresh:
            self._merge_template(seed)
        self.origin, self.clone = root / "origin.git", root / "clone"
        _git(root, "clone", "-q", "--bare", str(seed), str(self.origin))
        _git(root, "clone", "-q", str(self.origin), str(self.clone))

    def _merge_template(self, repo):
        _git(repo, "fetch", "-q", str(self.template), "main")
        _git(repo, "merge", "-q", "--no-edit", "--allow-unrelated-histories", "FETCH_HEAD")

    def change_template(self, files):
        _commit(self.template, files, "Template change")

    def change_cloud(self, files=None):
        """The weekly update landing in the cloud copy, or someone's own `files`."""
        checkout = self.root / f"checkout-{self.cloud[:8]}"
        _git(self.root, "clone", "-q", str(self.origin), str(checkout))
        if files:
            _commit(checkout, files)
        else:
            self._merge_template(checkout)
        _git(checkout, "push", "-q", "origin", "HEAD")

    def block_push(self):
        """GitHub goes on answering a fetch and refuses every push."""
        _git(self.origin, "config", "receive.hideRefs", "refs/heads/main")

    def unblock_push(self):
        _git(self.origin, "config", "--unset", "receive.hideRefs")

    def press(self):
        # A file:// URL, so a command quoted from an error survives a split.
        return self_update.apply_update(self.clone, template_url=self.template.as_uri())

    def follow(self, error):
        """Run what an error says to run, as it stands: no identity slipped in."""
        for command in error[error.index(": git ") + 2:].split("; "):
            subprocess.run(command.split(), cwd=self.clone, check=True, capture_output=True)

    def state(self):
        """What an update that changes nothing must leave alone."""
        files = {p.name: p.read_bytes() for p in self.clone.iterdir() if p.is_file()}
        return self.head, self.cloud, _git(self.clone, "status", "--porcelain"), files

    @property
    def head(self):
        return _git(self.clone, "rev-parse", "HEAD")

    @property
    def cloud(self):
        return _git(self.origin, "rev-parse", "main")

    @property
    def template_head(self):
        return _git(self.template, "rev-parse", "main")

    def assert_updated(self):
        """The clone and the cloud copy are level, and hold the template's latest."""
        assert self.head == self.cloud
        assert _contains(self.clone, self.template_head)


@pytest.fixture
def git_env(tmp_path, monkeypatch):
    """No git config but the repositories' own, on any machine: not the
    developer's name, signing or line endings, and none at all as in CI."""
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    config = tmp_path / "gitconfig"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("LC_ALL", "C")       # git's reasons are quoted, in its own language
    return config


@pytest.fixture
def copy(tmp_path, git_env):
    return Copy(tmp_path)


@pytest.fixture
def fresh_copy(tmp_path, git_env):
    return Copy(tmp_path, fresh=True)


# GitHub's answer for a commit the repository lacks, as gh reports it.
def _no_commit(sha):
    return gh.GhError(f"gh: No commit found for SHA: {sha} (HTTP 422)")


class TestUpdateAvailable:
    """tmp_path is not a git clone here, so only the cloud copy is asked."""

    @staticmethod
    def _fake_gh(mocker, error=None, sha="tpl-sha-123"):
        def fake_run(args, **kw):
            if "commits/main" in args[1]:
                return f"{sha}\n"
            if error:
                raise error
            return ""  # repos/<copy>/commits/<sha> → exit 0 = commit present
        mocker.patch.object(gh, "_run", side_effect=fake_run)

    def test_up_to_date_when_copy_contains_template_head(self, tmp_path, mocker):
        self._fake_gh(mocker)
        r = self_update.update_available(tmp_path, copy_repo="user/copy")
        assert r == {"available": False, "template_sha": "tpl-sha-123"}

    def test_update_available_when_commit_missing(self, tmp_path, mocker):
        self._fake_gh(mocker, _no_commit("tpl-sha-123"))
        r = self_update.update_available(tmp_path, copy_repo="user/copy")
        assert r == {"available": True, "template_sha": "tpl-sha-123"}

    def test_no_update_when_copy_is_the_template(self, tmp_path, mocker):
        run = mocker.patch.object(gh, "_run")
        r = self_update.update_available(tmp_path, copy_repo=self_update.TEMPLATE_REPO)
        assert r["available"] is False
        run.assert_not_called()   # short-circuits — never hits the API

    @pytest.mark.parametrize("message", [
        "HTTP 500: server error",
        # The repository itself is out of this sign-in's sight, which says
        # nothing about what it holds.
        "gh: Not Found (HTTP 404)",
        # The sha is in the message, and here it holds the digits.
        "gh api repos/user/copy/commits/ab422cd --silent timed out after 120s",
    ])
    def test_any_other_gh_error_propagates(self, tmp_path, mocker, message):
        self._fake_gh(mocker, gh.GhError(message), sha="ab422cd")
        with pytest.raises(gh.GhError):
            self_update.update_available(tmp_path, copy_repo="user/copy")


class TestUpdateAvailableForTheClone:
    """The weekly update merges into the cloud copy only, so the clone running
    the UI can be weeks behind a cloud copy that has everything."""

    @pytest.fixture
    def available(self, copy, mocker):
        def fake_run(args, **kw):
            if "commits/main" in args[1]:
                return copy.template_head + "\n"
            sha = args[1].rpartition("/")[2]
            if not _contains(copy.origin, sha):
                raise _no_commit(sha)
            return ""
        mocker.patch.object(gh, "_run", side_effect=fake_run)
        return lambda: self_update.update_available(copy.clone, copy_repo="user/copy")["available"]

    def test_the_button_shows_until_the_clone_has_it_too(self, copy, available):
        assert not available()
        copy.change_template({"app.py": "two\n"})
        assert available()                      # neither has it
        copy.change_cloud()
        assert available()                      # the clone still lacks it
        assert copy.press()["ok"]
        assert not available()

    def test_the_button_stays_after_a_failed_push(self, copy, available):
        copy.change_template({"app.py": "two\n"})
        copy.block_push()
        assert not copy.press()["ok"]
        assert available()

    def test_the_button_stays_after_a_failed_merge(self, copy, available):
        """The press fetched the template's commit and could not merge it."""
        copy.change_template({"lib.py": "new\n"})
        copy.change_cloud()
        copy.change_cloud({"app.py": "cloud\n"})
        _commit(copy.clone, {"app.py": "clone\n"})
        assert copy.press()["conflict"] is True
        assert available()

    def test_without_git_only_the_cloud_copy_counts(self, copy, tmp_path, mocker, monkeypatch):
        mocker.patch.object(gh, "_run", return_value="tpl-sha-123\n")
        monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
        r = self_update.update_available(copy.clone, copy_repo="user/copy")
        assert r["available"] is False


class TestApplyUpdate:
    def test_clean_update_merges_and_pushes(self, copy):
        copy.change_template({"app.py": "two\n"})
        assert copy.press() == {"ok": True, "updated": True}
        copy.assert_updated()
        assert (copy.clone / "app.py").read_text(encoding="utf-8") == "two\n"

    def test_already_up_to_date_skips_push(self, copy):
        copy.block_push()       # so a push, even of nothing, would fail
        before = copy.state()
        assert copy.press() == {"ok": True, "updated": False}
        assert copy.state() == before

    def test_a_clone_behind_its_cloud_copy(self, copy):
        """After a weekly update. The template used to be merged without the
        cloud copy's own merge, so the push was refused, and the next press said
        "Already up to date". There is nothing to push, so nothing is."""
        copy.change_template({"app.py": "two\n"})
        copy.change_cloud()
        copy.block_push()
        assert copy.press() == {"ok": True, "updated": True}
        copy.assert_updated()

    def test_a_clone_behind_both(self, copy):
        copy.change_template({"app.py": "two\n"})
        copy.change_cloud()
        copy.change_template({"app.py": "three\n"})
        assert copy.press() == {"ok": True, "updated": True}
        copy.assert_updated()

    def test_push_failure_reported_and_finished_by_the_next_press(self, copy):
        copy.change_template({"app.py": "two\n"})
        copy.block_push()
        r = copy.press()
        assert r["ok"] is False and r.get("conflict") is not True
        assert "push failed" in r["error"] and "Press Update again" in r["error"]
        assert "[remote rejected]" in r["error"]    # git's own reason, not its last line
        assert "restart the UI" in r["error"]       # the new code is on disk all the same
        assert _contains(copy.clone, copy.template_head)

        copy.unblock_push()
        # The clone had it already; sending it is what this press did.
        assert copy.press() == {"ok": True, "updated": True}
        copy.assert_updated()

    def test_a_failed_push_overtaken_by_a_weekly_update(self, copy):
        """The clone is then both ahead of its cloud copy and behind it."""
        copy.change_template({"app.py": "two\n"})
        copy.block_push()
        copy.press()
        copy.unblock_push()
        copy.change_cloud()
        assert copy.press() == {"ok": True, "updated": True}
        copy.assert_updated()

    @pytest.mark.parametrize("own, expected", [
        ({}, "Millhand <millhand@localhost>"),
        ({"user.name": "Person"}, "Person <millhand@localhost>"),
        ({"user.name": "Person", "user.email": "p@example.com"}, "Person <p@example.com>"),
    ])
    def test_the_merge_needs_no_git_identity_and_uses_the_persons(self, copy, git_env, own, expected):
        # git may guess an identity from the machine's name; with this it never does.
        _git(copy.clone, "config", "user.useConfigOnly", "true")
        for key, value in own.items():
            _git(copy.clone, "config", key, value)
        config = (copy.clone / ".git" / "config").read_bytes()
        copy.change_template({"app.py": "two\n"})
        assert copy.press() == {"ok": True, "updated": True}
        assert _git(copy.clone, "log", "-1", "--format=%an <%ae>") == expected
        assert _git(copy.clone, "log", "-1", "--format=%cn <%ce>") == expected
        assert (copy.clone / ".git" / "config").read_bytes() == config
        assert git_env.read_bytes() == b""

    def test_merge_conflict_aborts_and_does_not_push(self, copy):
        """The person's own edit is in the cloud copy and not in this clone, so
        by the time the template conflicts the clone has already moved: it goes
        back all the same, and the commands bring the edit in before settling it."""
        copy.change_cloud({"app.py": "mine\n", "extra.py": "mine\n"})
        copy.change_template({"app.py": "two\n"})
        (copy.clone / "notes.txt").write_text("notes\n", encoding="utf-8")
        before = copy.state()
        r = copy.press()
        assert r["ok"] is False and r["conflict"] is True
        assert "your copy and the template have different versions of app.py" in r["error"]
        assert "Nothing was changed" in r["error"]
        assert copy.state() == before

        copy.follow(r["error"])
        assert copy.press() == {"ok": True, "updated": True}
        copy.assert_updated()
        assert (copy.clone / "app.py").read_text(encoding="utf-8") == "two\n"
        assert (copy.clone / "extra.py").read_text(encoding="utf-8") == "mine\n"

    def test_a_conflict_with_the_cloud_copy_says_so(self, copy):
        copy.change_cloud({"app.py": "cloud\n"})
        _commit(copy.clone, {"app.py": "clone\n"})
        before = copy.state()
        r = copy.press()
        assert r["conflict"] is True
        assert "this Millhand folder and your copy on GitHub have different versions of app.py" in r["error"]
        assert r["error"].endswith("-X theirs origin main")
        assert copy.state() == before

    def test_a_failure_that_is_no_conflict_carries_gits_own_reason(self, copy):
        """Every merge failure used to be called a conflict, which is how a
        refusal for want of a name and email reached users as one, with no
        markers to find."""
        copy.change_template({"app.py": "two\n"})
        _git(copy.clone, "config", "merge.ff", "only")
        before = copy.state()
        r = copy.press()
        assert r["ok"] is False and r.get("conflict") is not True
        assert "fast-forward" in r["error"] and "different versions" not in r["error"]
        assert copy.state() == before

    def test_a_fresh_copys_first_update(self, fresh_copy):
        """A copy made with "Use this template" shares no ancestor with the
        template, and git refuses that merge without --allow-unrelated-histories."""
        fresh_copy.change_template({"new.py": "new\n"})
        assert fresh_copy.press() == {"ok": True, "updated": True}
        fresh_copy.assert_updated()

    def test_a_fresh_copys_conflict_names_a_command_that_works(self, fresh_copy):
        """With no shared ancestor every file the template changed conflicts,
        though the person edited none of them. The command has to work for someone
        with no git identity too, or they go round in a circle."""
        _git(fresh_copy.clone, "config", "user.useConfigOnly", "true")
        fresh_copy.change_template({"app.py": "two\n", "lib.py": "a\nB\nc\nd\n"})
        r = fresh_copy.press()
        assert r["conflict"] is True
        assert "different versions of app.py, lib.py" in r["error"]
        fresh_copy.follow(r["error"])
        assert fresh_copy.press() == {"ok": True, "updated": True}
        fresh_copy.assert_updated()
        assert _git(fresh_copy.clone, "diff", "HEAD", fresh_copy.template_head) == ""

    @pytest.mark.parametrize("settled", [False, True])
    def test_a_merge_the_person_has_not_finished_is_left_alone(self, copy, settled):
        """Once its files are settled `git status` calls the folder clean, and our
        own `merge --abort` would throw their work away."""
        _commit(copy.clone, {"app.py": "mine\n"})
        copy.change_template({"app.py": "two\n"})
        with pytest.raises(AssertionError, match="CONFLICT"):
            copy._merge_template(copy.clone)
        if settled:
            (copy.clone / "app.py").write_text("mine\n", encoding="utf-8")
            _git(copy.clone, "add", "app.py")
        before = copy.state()
        r = copy.press()
        assert r["ok"] is False and r.get("conflict") is not True
        assert "git commit" in r["error"] and "git merge --abort" in r["error"]
        assert copy.state() == before
        assert _git(copy.clone, "rev-parse", "MERGE_HEAD") == copy.template_head

    def test_refuses_dirty_working_tree(self, copy):
        copy.change_template({"new.py": "new\n"})
        _commit(copy.clone, {"Résumé.txt": "mine\n"})
        for name in ("Résumé.txt", "app.py", "package-lock.json"):
            (copy.clone / name).write_text("edited\n", encoding="utf-8")
        before = copy.state()
        r = copy.press()
        assert r["ok"] is False and r.get("conflict") is not True
        assert "changes to Résumé.txt, app.py, package-lock.json. Commit them" in r["error"]
        assert copy.state() == before

    def test_a_long_list_of_files_is_cut(self):
        assert self_update._names(list("abcdefg")) == "a, b, c, d, e and 2 more"

    @pytest.mark.parametrize("staged", [False, True])
    def test_a_lockfile_changed_by_setup_has_one_command(self, copy, staged):
        copy.change_template({"new.py": "new\n"})
        (copy.clone / "package-lock.json").write_text("{ }\n", encoding="utf-8")
        if staged:
            _git(copy.clone, "add", "package-lock.json")
        r = copy.press()
        assert r["ok"] is False
        assert r["error"].endswith(": git checkout HEAD package-lock.json")
        copy.follow(r["error"])
        assert copy.press() == {"ok": True, "updated": True}

    def test_an_untracked_file_does_not_block_an_update(self, copy):
        (copy.clone / "notes.txt").write_text("notes\n", encoding="utf-8")
        copy.change_template({"app.py": "two\n"})
        assert copy.press() == {"ok": True, "updated": True}
        assert (copy.clone / "notes.txt").read_text(encoding="utf-8") == "notes\n"
        assert _git(copy.clone, "status", "--porcelain") == "?? notes.txt"

    @pytest.mark.parametrize("ignored", [False, True])
    @pytest.mark.parametrize("arrives", ["change_template", "change_cloud"])
    def test_an_untracked_file_in_the_way_is_named_and_kept(self, copy, arrives, ignored):
        """git itself overwrites an ignored one, and those are the person's own: a
        resume or a search config, if the cloud copy ever got one."""
        (copy.clone / "notes.txt").write_text("mine\n", encoding="utf-8")
        if ignored:
            (copy.clone / ".git" / "info" / "exclude").write_text("notes.txt\n", encoding="utf-8")
        getattr(copy, arrives)({"notes.txt": "theirs\n"})
        before = copy.state()
        r = copy.press()
        assert r["ok"] is False and r.get("conflict") is not True
        assert r["error"].endswith(": notes.txt")
        assert copy.state() == before

    def test_template_out_of_reach(self, copy):
        copy.change_template({"app.py": "two\n"})
        copy.change_cloud()
        before = copy.state()
        r = self_update.apply_update(copy.clone, template_url=str(copy.root / "nowhere"))
        assert r["ok"] is False
        assert "latest version of the template" in r["error"]
        assert copy.state() == before

    def test_no_origin_remote(self, copy):
        _git(copy.clone, "remote", "remove", "origin")
        r = copy.press()
        assert r["ok"] is False
        assert "your copy on GitHub" in r["error"] and "origin" in r["error"]
        assert "press Update again" in r["error"] and "gh auth setup-git" in r["error"]

    def test_git_never_waits_for_a_sign_in(self, copy, mocker):
        """It would ask in the terminal behind the browser, and the page would
        stay on "Updating from the template" for as long as nobody looked there."""
        copy.change_template({"app.py": "two\n"})
        run = mocker.spy(subprocess, "run")
        assert copy.press()["ok"]
        assert {c.kwargs["env"]["GIT_TERMINAL_PROMPT"] for c in run.call_args_list} == {"0"}

    def test_refuses_when_not_on_main(self, copy):
        # On a feature branch, merging+pushing would pollute it and miss main.
        copy.change_template({"app.py": "two\n"})
        _git(copy.clone, "checkout", "-q", "-b", "feature-x")
        before = copy.state()
        r = copy.press()
        assert r["ok"] is False
        assert "main" in r["error"] and "feature-x" in r["error"]
        assert copy.state() == before

    def test_not_a_git_repo(self, copy, tmp_path):
        """Inside somebody else's repository is not a clone of this one."""
        inside = copy.clone / "millhand-from-a-zip"
        inside.mkdir()
        for folder in (tmp_path, inside):
            r = self_update.apply_update(folder)
            assert r["ok"] is False
            assert "not a git clone" in r["error"]

    def test_no_git_on_the_machine(self, copy, tmp_path, monkeypatch):
        monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
        r = copy.press()
        assert r["ok"] is False
        assert "git could not be started" in r["error"]
