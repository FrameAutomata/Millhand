"""pipeline/app/features.py: what a board can do right now, and who can fix
what it cannot. Every check runs against a tmp career-ops with the PATH lookup
and the SDK lookup stood in, so no answer here depends on this machine."""

import subprocess
import sys
from pathlib import Path

import pytest

from pipeline import batch_evaluate, soffice
from pipeline.app import features

ROOT = Path(__file__).resolve().parent.parent
ASK = "Ask whoever runs this server"


@pytest.fixture
def co(tmp_path):
    """A career-ops with nothing in it."""
    path = tmp_path / "career-ops"
    path.mkdir()
    return path


# Where `node` and `gh` are found while everything is ready; a test removes one.
_ON_PATH = ("node", "gh")


@pytest.fixture
def ready(co, monkeypatch):
    """Everything Add-Job and an apply kit need, hosted included: a provider key
    whose SDK is there, a CV, `requests`, node, merge-tracker.mjs and its
    node_modules, LibreOffice and the PDF packages."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(batch_evaluate, "provider_sdk_missing", lambda provider: None)
    monkeypatch.setattr(features, "_importable", lambda module: True)
    monkeypatch.setattr(soffice, "find_soffice", lambda: "/usr/bin/soffice")
    monkeypatch.setattr(soffice, "pdf_tools_missing", lambda: [])
    monkeypatch.setattr(features.shutil, "which",
                        lambda name, *a, **k: f"/usr/bin/{name}" if name in _ON_PATH else None)
    monkeypatch.delenv("GH_BIN", raising=False)
    (co / "cv.md").write_text("# Pat Doe", encoding="utf-8")
    (co / "merge-tracker.mjs").write_text("// stand-in", encoding="utf-8")
    (co / "node_modules").mkdir()
    return co


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A checkout the Setup Save can run from: setup-profile.mjs, the root
    package.json's packages installed, gh and node on PATH, and (hosted) the
    copy it writes to."""
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "setup-profile.mjs").write_text("// stand-in", encoding="utf-8")
    (root / "package.json").write_text(
        '{"dependencies": {"yaml": "^2", "pdf-parse": "^1"}}', encoding="utf-8")
    for name in ("yaml", "pdf-parse"):
        (root / "node_modules" / name).mkdir(parents=True)
    monkeypatch.setattr(features.shutil, "which",
                        lambda name, *a, **k: f"/usr/bin/{name}" if name in _ON_PATH else None)
    monkeypatch.delenv("GH_BIN", raising=False)
    monkeypatch.setenv("JOB_SEARCH_REPO", "pat/job-search")
    return root


def add_job(co, hosted):
    return features.report(co, hosted=hosted)["add_job"]


def setup(root, hosted):
    return features.report(root / "career-ops", hosted=hosted, root=root)["setup"]


def codes(feature):
    return [g["code"] for g in feature["missing"]]


class TestShape:
    @pytest.mark.parametrize("hosted", [False, True])
    def test_a_ready_board(self, ready, hosted):
        assert add_job(ready, hosted) == {
            "available": True, "missing": [], "limits": [],
            "who": "admin" if hosted else "you", "message": "", "paste_only": False}

    @pytest.mark.parametrize("hosted", [False, True])
    def test_who_is_always_one_of_the_two(self, co, hosted):
        assert add_job(co, hosted)["who"] in {features.YOU, features.ADMIN}

    def test_the_route_and_the_report_read_one_list(self, co):
        """report is built from add_job_gaps, which the pre-flight reads, so
        the page's sentence is the route's."""
        gaps = features.add_job_gaps(co, hosted=True)
        assert add_job(co, True)["message"] == features.first_blocker(gaps).message
        assert codes(add_job(co, True)) == [g.code for g in gaps if not g.limit]

    @pytest.mark.parametrize("hosted", [False, True])
    def test_each_missing_gap_says_who_fixes_it(self, co, monkeypatch, hosted):
        """The convention every feature copies: a gap is fixable, so it says by
        whom, in a sentence, and whether it stops the feature."""
        monkeypatch.setattr(features.shutil, "which", lambda *a, **k: None)
        monkeypatch.setattr(features, "_importable", lambda module: False)
        monkeypatch.delenv("GH_BIN", raising=False)
        monkeypatch.setattr(features.gh, "_WIN_GH_FALLBACKS", ())
        for name, feature in features.report(co, hosted=hosted, root=co).items():
            assert feature["missing"] or (hosted and name == "application"), feature
            for gap in feature["missing"]:
                assert set(gap) == {"code", "who", "message", "blocks"}
                assert gap["who"] in {features.YOU, features.ADMIN} and gap["message"]

    def test_every_feature_has_the_shared_shape(self, ready):
        for name, feature in features.report(ready, hosted=True).items():
            assert {"available", "missing", "limits", "who", "message"} <= set(feature), name


class TestProvider:
    def test_no_provider_locally_is_todays_sentence(self, ready, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        f = add_job(ready, False)
        assert f["available"] is False and codes(f) == [features.PROVIDER_KEY]
        assert f["who"] == "you"
        assert f["message"] == ("No LLM provider configured. Use ⚙ Setup → Local evaluation "
                                "to pick one, or add an API key to .env.")

    def test_no_key_hosted_is_the_persons_to_add_in_setup(self, ready, monkeypatch):
        """The hosted wizard writes the board's key, so this is theirs — and a
        key saved to GitHub before cannot be read back, so the sentence says to
        type it again rather than "add yours", which reads as done."""
        monkeypatch.delenv("GEMINI_API_KEY")
        f = add_job(ready, True)
        assert f["who"] == "you" and f["message"] == features.NO_KEY_HOSTED
        assert "⚙ Setup" in f["message"] and "type it again" in f["message"]
        assert "ask whoever runs this server" in f["message"]

    def test_a_chosen_provider_with_no_key_hosted_is_the_persons_too(self, ready, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        monkeypatch.setenv("BATCH_PROVIDER", "anthropic")
        f = add_job(ready, True)
        assert f["who"] == "you" and f["message"] == features.NO_KEY_HOSTED

    def test_an_unknown_provider_hosted_is_the_admins(self, ready, monkeypatch):
        """Not one the wizard can choose, so the server's configuration."""
        monkeypatch.setenv("BATCH_PROVIDER", "nonesuch")
        f = add_job(ready, True)
        assert f["who"] == "admin" and f["message"].startswith("This server has no AI provider")
        assert ASK in f["message"]

    def test_a_chosen_provider_with_no_key(self, ready, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        monkeypatch.setenv("BATCH_PROVIDER", "anthropic")
        f = add_job(ready, False)
        assert codes(f) == [features.PROVIDER_KEY]
        assert "ANTHROPIC_API_KEY" in f["message"] and "Setup" in f["message"]

    def test_an_unknown_provider_is_not_configured(self, ready, monkeypatch):
        monkeypatch.setenv("BATCH_PROVIDER", "nonesuch")
        f = add_job(ready, False)
        assert f["available"] is False and codes(f) == [features.PROVIDER_KEY]
        assert "'nonesuch'" in f["message"]

    def test_ollama_needs_no_key(self, ready, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        monkeypatch.setenv("BATCH_PROVIDER", "ollama")
        assert add_job(ready, True)["available"] is True

    @pytest.mark.parametrize("hosted, who", [(False, "you"), (True, "admin")])
    def test_a_missing_sdk(self, ready, monkeypatch, hosted, who):
        monkeypatch.setattr(batch_evaluate, "provider_sdk_missing", lambda p: "google.genai")
        f = add_job(ready, hosted)
        assert f["available"] is False and codes(f) == [features.PROVIDER_SDK]
        assert f["who"] == who and "google.genai" in f["message"]

    def test_the_sdk_is_asked_about_the_detected_provider(self, ready, monkeypatch):
        asked = []
        monkeypatch.setattr(batch_evaluate, "provider_sdk_missing",
                            lambda p: asked.append(p) or None)
        add_job(ready, False)
        assert asked and set(asked) == {"gemini"}      # every feature asks the same one


class TestAgentCliProvider:
    """claude-code (#299): an agent CLI on one person's sign-in, not a key."""

    @pytest.fixture
    def chosen(self, ready, monkeypatch):
        monkeypatch.setenv("BATCH_PROVIDER", "claude-code")

        def installed(yes):
            found = _ON_PATH + (("claude",) if yes else ())
            monkeypatch.setattr(features.shutil, "which",
                                lambda name, *a, **k: f"/usr/bin/{name}" if name in found else None)
        installed(True)
        return ready, installed

    def test_installed_is_ready_locally_without_a_key(self, chosen, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        assert add_job(chosen[0], False)["available"] is True

    def test_missing_says_to_install_it(self, chosen):
        ready, installed = chosen
        installed(False)
        f = add_job(ready, False)
        assert f["available"] is False and codes(f) == [features.PROVIDER_SDK]
        assert f["who"] == "you" and "`claude` isn't installed" in f["message"]

    @pytest.mark.parametrize("there", [True, False])
    def test_a_hosted_board_never_uses_it(self, chosen, there):
        ready, installed = chosen
        installed(there)
        f = add_job(ready, True)
        assert f["available"] is False and f["who"] == "admin"
        assert "Claude Code" in f["message"] and ASK in f["message"]

    @pytest.mark.parametrize("hosted, who", [(False, "you"), (True, "admin")])
    def test_as_the_tailoring_provider(self, ready, monkeypatch, hosted, who):
        monkeypatch.setenv("TAILOR_PROVIDER", "claude-code")
        k = features.report(ready, hosted=hosted)["kit"]
        assert codes(k) == [features.TAILOR_PROVIDER] and k["who"] == who


class TestCandidateProfile:
    @pytest.mark.parametrize("rel", ["cv.md", "config/profile.yml"])
    def test_either_file_is_enough(self, ready, rel):
        (ready / "cv.md").unlink()
        (ready / rel).parent.mkdir(parents=True, exist_ok=True)
        (ready / rel).write_text("something", encoding="utf-8")
        assert add_job(ready, False)["available"] is True

    def test_whitespace_is_not_a_profile(self, ready):
        (ready / "cv.md").write_text("  \n\n ", encoding="utf-8")
        assert codes(add_job(ready, False)) == [features.CANDIDATE_PROFILE]

    def test_an_unreadable_file_is_not_a_profile(self, ready):
        (ready / "cv.md").unlink()
        (ready / "cv.md").mkdir()                     # IsADirectoryError on read
        assert codes(add_job(ready, False)) == [features.CANDIDATE_PROFILE]

    def test_locally_it_points_at_setup(self, ready):
        (ready / "cv.md").unlink()
        f = add_job(ready, False)
        assert f["who"] == "you"
        assert f["message"] == ("cv.md and profile.yml not found in career-ops. Complete "
                                "the Setup wizard first.")

    def test_hosted_it_is_the_persons_in_setup(self, ready):
        """The Setup wizard runs on the hosted page, so the person's own
        profile is theirs to put there, and the page offers ⚙ Setup."""
        (ready / "cv.md").unlink()
        f = add_job(ready, True)
        assert f["who"] == "you"
        assert f["message"] == "Your profile isn't on this board yet. Finish ⚙ Setup to add it."


class TestRequests:
    @pytest.mark.parametrize("hosted", [False, True])
    def test_no_requests_makes_it_paste_only(self, ready, monkeypatch, hosted):
        monkeypatch.setattr(features, "_importable", lambda module: module != "requests")
        f = add_job(ready, hosted)
        assert f["available"] is True and f["paste_only"] is True
        # A limit, not a gap: the feature works around it, and --strict
        # never fails on one.
        assert f["limits"] == ["paste_only"] and f["missing"] == [] and f["message"] == ""

    def test_the_hosted_sentence_is_the_routes(self, monkeypatch):
        monkeypatch.setattr(features, "_importable", lambda module: False)
        assert features.link_gap(hosted=True).message == features.NO_LINKS

    def test_importable_does_not_import(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "requests", None)
        assert features._importable("requests") is False
        assert features._importable("no_such_module_anywhere") is False
        assert features._importable("json") is True


class TestAdminFix:
    """`hosted check` is read by the admin, and an admin gap's `message` is the
    person's, ending "Ask whoever runs this server": printed there it told the
    admin to ask the admin. Each admin gap also says what the admin does about
    it, and only the admin's reader is handed that."""

    @staticmethod
    def _everything_missing(co, monkeypatch):
        monkeypatch.setattr(batch_evaluate, "provider_sdk_missing", lambda p: "google.genai")
        monkeypatch.setattr(features.shutil, "which", lambda *a, **k: None)
        monkeypatch.delenv("JOB_SEARCH_REPO", raising=False)

    def test_every_hosted_admin_gap_says_what_to_do(self, ready, monkeypatch, tmp_path):
        self._everything_missing(ready, monkeypatch)
        (ready / "merge-tracker.mjs").unlink()
        (ready / "node_modules").rmdir()
        gaps = (features.add_job_gaps(ready, hosted=True)
                + features.setup_gaps(tmp_path / "empty-checkout", hosted=True)
                + [features.github_gap(hosted=True, doing="x")])
        monkeypatch.setenv("BATCH_PROVIDER", "nonesuch")
        gaps += features.provider_gaps(hosted=True)
        monkeypatch.setattr(features, "_importable", lambda module: False)
        gaps += features.recheck_gaps(hosted=True) + features.run_daily_gaps(hosted=True)
        admin = [g for g in gaps if g.who == features.ADMIN and not g.limit]
        assert {g.code for g in admin} >= {
            features.PROVIDER_KEY, features.PROVIDER_SDK, features.NODE,
            features.CAREER_OPS_CHECKOUT, features.CAREER_OPS_DEPS, features.GITHUB,
            features.SETUP_SCRIPT, features.SETUP_DEPS, features.REQUESTS}
        for g in admin:
            assert g.fix, g
            assert ASK not in g.fix, g

    def test_the_two_github_causes_have_their_own_fix(self, monkeypatch):
        monkeypatch.setattr(features.gh, "_resolve_gh", lambda: None)
        assert "gh isn't on the board's PATH" in features.github_gap(hosted=True, doing="x").fix
        monkeypatch.setattr(features.gh, "_resolve_gh", lambda: "/usr/bin/gh")
        monkeypatch.delenv("JOB_SEARCH_REPO", raising=False)
        assert "JOB_SEARCH_REPO" in features.github_gap(hosted=True, doing="x").fix

    def test_only_the_admins_reader_is_handed_it(self, ready, monkeypatch):
        """The page's payload keeps its shape; `hosted check` asks for_admin."""
        self._everything_missing(ready, monkeypatch)
        page = features.report(ready, hosted=True, root=ready)
        assert all("fix" not in g for f in page.values() for g in f["missing"])
        assert all("fix" not in f for f in page.values())
        admin = features.report(ready, hosted=True, root=ready, for_admin=True)
        assert admin["add_job"]["fix"] == next(
            g for g in features.add_job_gaps(ready, hosted=True) if g.blocks).fix
        assert all("fix" in g for f in admin.values() for g in f["missing"])


class TestMerge:
    CASES = {
        features.NODE: lambda co, mp: mp.setattr(features.shutil, "which", lambda *a, **k: None),
        features.CAREER_OPS_CHECKOUT: lambda co, mp: (co / "merge-tracker.mjs").unlink(),
        features.CAREER_OPS_DEPS: lambda co, mp: (co / "node_modules").rmdir(),
    }

    @pytest.mark.parametrize("code", list(CASES))
    def test_hosted_each_one_blocks(self, ready, monkeypatch, code):
        self.CASES[code](ready, monkeypatch)
        f = add_job(ready, True)
        assert f["available"] is False and codes(f) == [code] and f["who"] == "admin"
        assert f["message"].startswith("This server can't add jobs to your board yet (")
        assert f["message"].endswith(f"{ASK}.")
        assert features._MERGE_NEEDS[code] in f["message"]

    @pytest.mark.parametrize("code", list(CASES))
    def test_locally_each_one_is_listed_and_does_not_block(self, ready, monkeypatch, code):
        self.CASES[code](ready, monkeypatch)
        f = add_job(ready, False)
        assert f["available"] is True and codes(f) == [code] and f["message"] == ""

    def test_node_is_looked_up_on_path(self, ready, monkeypatch):
        asked = []
        monkeypatch.setattr(features.shutil, "which", lambda name, *a, **k: asked.append(name))
        features.add_job_gaps(ready, hosted=False)
        assert asked == ["node"]


class TestOrder:
    def test_the_first_blocker_is_the_one_told(self, co, monkeypatch):
        """Nothing is ready: the provider is named first, as the route refuses
        it first, and every gap is still listed."""
        monkeypatch.setattr(features, "_importable", lambda module: False)
        monkeypatch.setattr(features.shutil, "which", lambda *a, **k: None)
        f = add_job(co, True)
        assert codes(f) == [features.PROVIDER_KEY, features.CANDIDATE_PROFILE,
                            features.NODE, features.CAREER_OPS_CHECKOUT,
                            features.CAREER_OPS_DEPS]
        assert f["message"] == features.NO_KEY_HOSTED
        assert f["paste_only"] is True and f["limits"] == ["paste_only"]

    def test_profile_before_merge(self, ready):
        (ready / "cv.md").unlink()
        (ready / "node_modules").rmdir()
        assert add_job(ready, True)["message"].startswith("Your profile isn't on this board")


class TestSetup:
    """The Setup wizard's Save: node runs setup-profile.mjs, which imports the
    root package.json's packages, and gh writes the copy's secrets. All the
    server's, so hosted every gap is the admin's."""

    @pytest.mark.parametrize("hosted", [False, True])
    def test_a_ready_checkout(self, checkout, hosted):
        f = setup(checkout, hosted)
        assert f["available"] is True and f["missing"] == [] and f["limits"] == []

    CASES = {
        features.NODE: lambda root, mp: mp.setattr(
            features.shutil, "which",
            lambda name, *a, **k: "/usr/bin/gh" if name == "gh" else None),
        features.SETUP_SCRIPT: lambda root, mp: (root / "setup-profile.mjs").unlink(),
        features.SETUP_DEPS: lambda root, mp: (root / "node_modules" / "pdf-parse").rmdir(),
        # gh.py also looks in Windows' standard install folders, where a CI
        # runner has a real gh, so those are emptied too.
        features.GITHUB: lambda root, mp: (
            mp.setattr(features.shutil, "which",
                       lambda name, *a, **k: "/usr/bin/node" if name == "node" else None),
            mp.setattr(features.gh, "_WIN_GH_FALLBACKS", ())),
    }

    @pytest.mark.parametrize("code", list(CASES))
    def test_hosted_each_one_is_the_admins(self, checkout, monkeypatch, code):
        self.CASES[code](checkout, monkeypatch)
        f = setup(checkout, True)
        assert f["available"] is False and codes(f) == [code] and f["who"] == "admin"
        assert f["message"].startswith("This server can't save your setup yet (")
        assert f["message"].endswith(f"{ASK}.")

    @pytest.mark.parametrize("code", list(CASES))
    def test_locally_each_one_is_yours_and_blocks(self, checkout, monkeypatch, code):
        self.CASES[code](checkout, monkeypatch)
        f = setup(checkout, False)
        assert f["available"] is False and codes(f) == [code] and f["who"] == "you"

    def test_the_packages_are_the_root_package_jsons(self, checkout):
        """Read from the file setup-profile.mjs is installed by, so a new
        dependency needs no edit here."""
        (checkout / "package.json").write_text(
            '{"dependencies": {"yaml": "^2", "pdf-parse": "^1", "left-pad": "^1"}}',
            encoding="utf-8")
        f = setup(checkout, True)
        assert codes(f) == [features.SETUP_DEPS] and "left-pad" in f["message"]

    def test_hosted_the_copy_must_be_named(self, checkout, monkeypatch):
        """A board names its copy (JOB_SEARCH_REPO); reading a git remote would
        be a subprocess. A local copy reads its origin, so it is not asked."""
        monkeypatch.delenv("JOB_SEARCH_REPO")
        assert codes(setup(checkout, True)) == [features.GITHUB]
        assert setup(checkout, False)["available"] is True

    def test_gh_bin_is_where_gh_is_looked_for_first(self, checkout, monkeypatch, tmp_path):
        """gh.py's own resolution, so a board whose gh is GH_BIN reads ready."""
        binary = tmp_path / "gh-elsewhere"
        binary.write_text("", encoding="utf-8")
        monkeypatch.setenv("GH_BIN", str(binary))
        self.CASES[features.GITHUB](checkout, monkeypatch)
        assert setup(checkout, True)["available"] is True

    def test_the_token_is_never_asked_about(self, checkout, monkeypatch):
        """millhand-check runs without GH_TOKEN; the page and it must agree."""
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        assert setup(checkout, True)["available"] is True

    def test_root_defaults_to_this_checkout(self):
        assert features._REPO_ROOT == ROOT
        assert (ROOT / "setup-profile.mjs").is_file() and (ROOT / "package.json").is_file()


class TestRunDaily:
    """▶ Run now: gh, and hosted the copy it names. The token is said when
    GitHub answers, never asked about here."""

    @pytest.mark.parametrize("hosted", [False, True])
    def test_a_ready_checkout(self, checkout, hosted):
        f = features.report(checkout / "career-ops", hosted=hosted, root=checkout)["run_daily"]
        assert f == {"available": True, "missing": [], "limits": [],
                     "who": "admin" if hosted else "you", "message": ""}

    @pytest.mark.parametrize("hosted, who, said", [
        (True, "admin", "This server can't start a search yet (the GitHub CLI isn't installed). "
                        f"{ASK}."),
        (False, "you", "The GitHub CLI (gh) isn't installed. Install it from "
                       "https://cli.github.com, then run `gh auth login`."),
    ])
    def test_no_gh(self, checkout, monkeypatch, hosted, who, said):
        TestSetup.CASES[features.GITHUB](checkout, monkeypatch)
        f = features.report(checkout / "career-ops", hosted=hosted, root=checkout)["run_daily"]
        assert f["available"] is False and codes(f) == [features.GITHUB]
        assert (f["who"], f["message"]) == (who, said)

    def test_hosted_the_copy_must_be_named(self, checkout, monkeypatch):
        monkeypatch.delenv("JOB_SEARCH_REPO")
        assert codes(features.report(checkout, hosted=True, root=checkout)["run_daily"]) == [
            features.GITHUB]
        assert features.run_daily_gaps(hosted=False) == []

    def test_the_token_is_never_asked_about(self, checkout, monkeypatch):
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        assert features.run_daily_gaps(hosted=True) == []


class TestRecheck:
    """The re-check needs `requests` for every fetch; jobspy only for Indeed,
    which a board never has, so its absence is a limit — the LinkedIn half
    runs — and never a gap, which would fail `hosted check --strict` on every
    board for good."""

    @pytest.fixture
    def indeed(self, monkeypatch):
        """Whether this server can check Indeed, as screen answers it; and the
        askings, so a test can see features asked screen and nothing else."""
        state = {"available": True, "asked": 0}

        def available():
            state["asked"] += 1
            return state["available"]
        monkeypatch.setattr(features.screen, "indeed_liveness_available", available)
        return state

    def recheck(self, co, hosted):
        return features.report(co, hosted=hosted, root=co)["recheck"]

    @pytest.mark.parametrize("hosted", [False, True])
    def test_ready_with_both(self, ready, indeed, hosted):
        assert self.recheck(ready, hosted) == {
            "available": True, "missing": [], "limits": [],
            "who": "admin" if hosted else "you", "message": ""}

    @pytest.mark.parametrize("hosted", [False, True])
    def test_without_jobspy_indeed_is_a_limit(self, ready, indeed, hosted):
        indeed["available"] = False
        f = self.recheck(ready, hosted)
        assert f["available"] is True and f["missing"] == [] and f["message"] == ""
        assert f["limits"] == [features.INDEED]
        assert indeed["asked"] >= 1          # the re-check's own answer, not a copy

    @pytest.mark.parametrize("hosted, who, part", [(True, "admin", ASK),
                                                   (False, "you", "./setup.sh")])
    def test_without_requests_it_cannot_run(self, ready, indeed, monkeypatch, hosted, who, part):
        monkeypatch.setattr(features, "_importable", lambda module: module != "requests")
        f = self.recheck(ready, hosted)
        assert f["available"] is False and codes(f) == [features.REQUESTS]
        assert f["who"] == who and part in f["message"]
        assert f["limits"] == []         # not Add-Job's paste-only: here it blocks

    def test_add_job_and_the_recheck_read_requests_differently(self, ready, indeed,
                                                               monkeypatch):
        """One package, a limit for one feature and a blocker for the other:
        why a limit is the gap's own (Gap.limit), not its code's."""
        monkeypatch.setattr(features, "_importable", lambda module: module != "requests")
        report = features.report(ready, hosted=True, root=ready)
        assert report["add_job"]["limits"] == [features.PASTE_ONLY]
        assert report["add_job"]["available"] is True
        assert report["recheck"]["available"] is False


class TestCheap:
    def test_report_starts_no_process_and_opens_no_socket(self, ready, monkeypatch):
        """The page asks on every load."""
        import socket

        def refuse(*a, **k):
            raise AssertionError("features.report reached for a process or the network")
        monkeypatch.setattr(subprocess, "Popen", refuse)
        monkeypatch.setattr(socket, "socket", refuse)
        monkeypatch.setattr(socket, "getaddrinfo", refuse)
        assert add_job(ready, True)["available"] is True
        features.report(ready, hosted=True, root=ready)       # every feature, setup too

    def test_importable_without_its_optional_dependencies(self):
        """`hosted check` imports this to name what a board is missing, so it
        must import on a board missing all of it. A fresh interpreter, because
        conftest has imported the server, yaml and the SDKs into this one."""
        probe = ("import sys\n"
                 "for m in ('fastapi', 'pydantic', 'starlette', 'markdown', 'yaml', "
                 "'requests', 'urllib3', 'dotenv', 'anthropic', 'openai', 'google', "
                 "'docx', 'pdfplumber', 'pipeline.resume_tailor'):\n"
                 "    sys.modules[m] = None\n"
                 "import tempfile, pathlib\n"
                 "from pipeline.app import features\n"
                 "r = features.report(pathlib.Path(tempfile.mkdtemp()), hosted=True)\n"
                 "assert r['add_job']['paste_only'] is True, r\n"
                 "assert r['kit']['tailors'] is False, r\n"
                 "assert 'pipeline.handoff' not in sys.modules\n")
        res = subprocess.run([sys.executable, "-c", probe], cwd=ROOT,
                             capture_output=True, text=True)
        assert res.returncode == 0, res.stderr


def test_hosted_check_reads_the_real_report(ready, checkout, monkeypatch, capsys):
    """The admin's view prints the same answer: pipeline/hosted.py was written
    against this signature, and only a call through it holds the two together.
    A gap the person closes in ⚙ Setup is tagged theirs and passes --strict; one
    only the admin can close fails it."""
    from pipeline import hosted, screen
    monkeypatch.setenv("CAREER_OPS_PATH", str(ready))
    monkeypatch.setattr(screen, "indeed_liveness_available", lambda: False)   # a board's
    (ready / "cv.md").unlink()
    assert hosted.check(checkout, strict=True) == 0
    assert capsys.readouterr().out.splitlines() == [
        "add_job: not ready — Your profile isn't on this board yet. Finish ⚙ Setup to add "
        "it. [theirs to fix, in ⚙ Setup]",
        "setup: ready",
        "run_daily: ready",
        "recheck: ready",
        "  - Indeed roles are not checked here (python-jobspy is not installed, as on every "
        "board); the daily run on GitHub checks them",
        "kit: not ready — Your profile isn't on this board yet. Finish ⚙ Setup to add "
        "it. [theirs to fix, in ⚙ Setup]",
        "interview_prep: not ready — Your profile isn't on this board yet. Finish ⚙ Setup "
        "to add it. [theirs to fix, in ⚙ Setup]",
        "application: not on a board. Filling in forms on a hosted board needs the form filler as a service of its "
        'own (README, "A form filler for a hosted board").',
    ]
    (checkout / "setup-profile.mjs").unlink()
    assert hosted.check(checkout, strict=True) == 1
    assert ("setup: not ready — setup-profile.mjs is missing from the board's checkout — "
            "pull the checkout again. [yours to fix]"
            in capsys.readouterr().out.splitlines())


class TestKit:
    """The apply kit: the providers its letter and its résumé call and the
    profile block it; a server that cannot make a résumé PDF does not — the
    kit still has the posting, a letter, the answers and the person's own
    résumé — and says so."""

    @staticmethod
    def kit(co, hosted):
        return features.report(co, hosted=hosted)["kit"]

    @pytest.mark.parametrize("hosted", [False, True])
    def test_a_ready_board(self, ready, hosted):
        assert self.kit(ready, hosted) == {
            "available": True, "missing": [], "limits": [],
            "who": "admin" if hosted else "you", "message": "", "tailors": True}

    def test_the_route_reads_the_same_list(self, co):
        gaps = features.kit_gaps(co, hosted=True)
        assert self.kit(co, True)["message"] == features.first_blocker(gaps).message
        assert features.kit_feature(co, hosted=True) == self.kit(co, True)

    @pytest.mark.parametrize("hosted", [False, True])
    def test_no_profile_blocks(self, ready, hosted):
        (ready / "cv.md").unlink()
        k = self.kit(ready, hosted)
        assert k["available"] is False and codes(k) == [features.CANDIDATE_PROFILE]
        assert k["message"] == features.profile_gap(ready, hosted=hosted).message

    @pytest.mark.parametrize("hosted", [False, True])
    def test_no_provider_blocks(self, ready, monkeypatch, hosted):
        monkeypatch.delenv("GEMINI_API_KEY")
        k = self.kit(ready, hosted)
        assert k["available"] is False and codes(k) == [features.PROVIDER_KEY]

    @pytest.mark.parametrize("missing", ["soffice", "packages"])
    def test_no_pdf_renderer_does_not_block(self, ready, monkeypatch, missing):
        if missing == "soffice":
            monkeypatch.setattr(soffice, "find_soffice", lambda: None)
        else:
            monkeypatch.setattr(soffice, "pdf_tools_missing", lambda: ["python-docx"])
        local, hosted = self.kit(ready, False), self.kit(ready, True)
        for k in (local, hosted):
            assert k["available"] is True and k["tailors"] is False
            assert codes(k) == [features.RESUME_PDF] and k["missing"][0]["blocks"] is False
        assert hosted["missing"][0]["who"] == "admin"
        assert hosted["missing"][0]["message"] == (
            "This server can't make résumé PDFs yet, so kits come without a tailored "
            f"résumé. {ASK}.")
        assert local["missing"][0]["who"] == "you"
        assert ("LibreOffice" if missing == "soffice" else "python-docx") in \
            local["missing"][0]["message"]

    def test_the_admin_is_told_what_to_install(self, ready, monkeypatch):
        monkeypatch.setattr(soffice, "find_soffice", lambda: None)
        monkeypatch.setattr(soffice, "pdf_tools_missing", lambda: ["pdfplumber"])
        [gap] = features.report(ready, hosted=True, for_admin=True)["kit"]["missing"]
        assert "soffice" in gap["fix"] and "pdfplumber" in gap["fix"] and ASK not in gap["fix"]

    def test_an_add_job_is_unaffected_by_the_renderer(self, ready, monkeypatch):
        monkeypatch.setattr(soffice, "find_soffice", lambda: None)
        assert add_job(ready, True)["missing"] == []

    @pytest.mark.parametrize("hosted, who", [(False, "you"), (True, "you")])
    def test_a_tailoring_provider_without_its_key_blocks(self, ready, monkeypatch, hosted, who):
        """The résumé's caller resolves TAILOR_PROVIDER ahead of the evaluation's
        provider, so the evaluation being ready said nothing about it."""
        monkeypatch.setenv("TAILOR_PROVIDER", "anthropic")
        k = self.kit(ready, hosted)
        assert k["available"] is False and codes(k) == [features.TAILOR_PROVIDER]
        assert k["who"] == who and "anthropic" in k["message"]
        assert add_job(ready, hosted)["available"] is True     # the evaluation is not its

    def test_a_tailoring_provider_with_its_key_and_sdk_is_ready(self, ready, monkeypatch):
        monkeypatch.setenv("TAILOR_PROVIDER", "anthropic")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
        assert self.kit(ready, True)["available"] is True

    def test_a_tailoring_providers_sdk_is_asked_about(self, ready, monkeypatch):
        monkeypatch.setenv("TAILOR_PROVIDER", "anthropic")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
        monkeypatch.setattr(batch_evaluate, "provider_sdk_missing",
                            lambda p: "anthropic" if p == "anthropic" else None)
        k = self.kit(ready, True)
        assert codes(k) == [features.TAILOR_PROVIDER] and k["who"] == "admin"

    def test_the_evaluations_own_provider_is_asked_about_once(self, ready, monkeypatch):
        monkeypatch.setenv("BATCH_PROVIDER", "gemini")
        monkeypatch.setenv("TAILOR_PROVIDER", "Gemini")
        monkeypatch.delenv("GEMINI_API_KEY")
        assert codes(self.kit(ready, True)) == [features.PROVIDER_KEY]

    @pytest.mark.parametrize("hosted, who", [(False, "you"), (True, "admin")])
    def test_an_unknown_tailoring_provider(self, ready, monkeypatch, hosted, who):
        monkeypatch.setenv("TAILOR_PROVIDER", "nonesuch")
        k = self.kit(ready, hosted)
        assert codes(k) == [features.TAILOR_PROVIDER] and k["who"] == who


class TestInterviewPrep:
    """Interview prep: the provider its one call goes to and the profile it
    reads, and nothing else — no merge (it never reaches the tracker), no
    link (it fetches nothing), no PDF tools."""

    @staticmethod
    def prep(co, hosted):
        return features.report(co, hosted=hosted)["interview_prep"]

    @pytest.mark.parametrize("hosted", [False, True])
    def test_a_ready_board(self, ready, hosted):
        assert self.prep(ready, hosted) == {
            "available": True, "missing": [], "limits": [],
            "who": "admin" if hosted else "you", "message": ""}

    @pytest.mark.parametrize("hosted", [False, True])
    def test_its_gaps_are_the_provider_and_the_profile(self, co, monkeypatch, hosted):
        monkeypatch.setattr(features, "_importable", lambda module: False)
        monkeypatch.setattr(soffice, "find_soffice", lambda: None)
        monkeypatch.setattr(features.shutil, "which", lambda *a, **k: None)
        gaps = features.interview_prep_gaps(co, hosted=hosted)
        assert [g.code for g in gaps] == [features.PROVIDER_KEY, features.CANDIDATE_PROFILE]
        assert gaps == features.provider_gaps(hosted=hosted) + [
            features.profile_gap(co, hosted=hosted)]
        p = self.prep(co, hosted)
        assert p["available"] is False and p["limits"] == []
        assert p["message"] == features.first_blocker(gaps).message

    @pytest.mark.parametrize("hosted", [False, True])
    def test_no_profile_is_setups_sentence(self, ready, hosted):
        (ready / "cv.md").unlink()
        p = self.prep(ready, hosted)
        assert p["available"] is False and codes(p) == [features.CANDIDATE_PROFILE]
        assert p["who"] == "you" and p["message"] == features.profile_gap(
            ready, hosted=hosted).message

    def test_what_a_kit_needs_beyond_that_does_not_touch_it(self, ready, monkeypatch):
        monkeypatch.setattr(soffice, "find_soffice", lambda: None)
        monkeypatch.setenv("TAILOR_PROVIDER", "anthropic")
        monkeypatch.setattr(features.shutil, "which", lambda *a, **k: None)   # no node
        assert self.prep(ready, True)["available"] is True
        assert self.prep(ready, True)["missing"] == []


def test_a_gap_the_admin_can_close_fails_strict_where_a_limit_does_not(ready, checkout,
                                                                       monkeypatch, capsys):
    """One convention for what a feature works around: a board without jobspy
    is by design (the `indeed` limit, green under --strict), a board without
    LibreOffice is not — the board package carries it — so the kit's
    `resume_pdf` is a non-blocking admin gap, named with its fix, and --strict
    fails on it while the kit itself stays available."""
    from pipeline import hosted, screen
    monkeypatch.setenv("CAREER_OPS_PATH", str(ready))
    monkeypatch.setattr(screen, "indeed_liveness_available", lambda: False)
    assert hosted.check(checkout, strict=True) == 0
    capsys.readouterr()
    monkeypatch.setattr(soffice, "find_soffice", lambda: None)
    assert hosted.check(checkout, strict=True) == 1
    out = capsys.readouterr().out.splitlines()
    assert "kit: ready, with gaps" in out
    assert any(line.startswith("  - soffice isn't on the board's PATH") and
               line.endswith("[yours to fix]") for line in out), out
