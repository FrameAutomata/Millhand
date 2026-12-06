"""pipeline/app/features.py: what a board can do right now, and who can fix
what it cannot. Every check runs against a tmp career-ops with the PATH lookup
and the SDK lookup stood in, so no answer here depends on this machine."""

import subprocess
import sys
from pathlib import Path

import pytest

from pipeline import batch_evaluate
from pipeline.app import features

ROOT = Path(__file__).resolve().parent.parent
ASK = "Ask whoever runs this server"


@pytest.fixture
def co(tmp_path):
    """A career-ops with nothing in it."""
    path = tmp_path / "career-ops"
    path.mkdir()
    return path


@pytest.fixture
def ready(co, monkeypatch):
    """Everything Add-Job needs, hosted included: a provider key whose SDK is
    there, a CV, `requests`, node, merge-tracker.mjs and its node_modules."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(batch_evaluate, "provider_sdk_missing", lambda provider: None)
    monkeypatch.setattr(features, "_importable", lambda module: True)
    monkeypatch.setattr(features.shutil, "which",
                        lambda name, *a, **k: f"/usr/bin/{name}" if name == "node" else None)
    (co / "cv.md").write_text("# Pat Doe", encoding="utf-8")
    (co / "merge-tracker.mjs").write_text("// stand-in", encoding="utf-8")
    (co / "node_modules").mkdir()
    return co


def add_job(co, hosted):
    return features.report(co, hosted=hosted)["add_job"]


class TestShape:
    @pytest.mark.parametrize("hosted", [False, True])
    def test_a_ready_board(self, ready, hosted):
        assert add_job(ready, hosted) == {
            "available": True, "missing": [], "who": "admin" if hosted else "you",
            "message": "", "paste_only": False}

    @pytest.mark.parametrize("hosted", [False, True])
    def test_who_is_always_one_of_the_two(self, co, hosted):
        assert add_job(co, hosted)["who"] in {features.YOU, features.ADMIN}

    def test_the_route_and_the_report_read_one_list(self, co):
        """report is built from add_job_gaps, which the pre-flight reads, so
        the page's sentence is the route's."""
        gaps = features.add_job_gaps(co, hosted=True)
        assert add_job(co, True)["message"] == features.first_blocker(gaps).message
        assert add_job(co, True)["missing"] == [g.code for g in gaps]


class TestProvider:
    def test_no_provider_locally_is_todays_sentence(self, ready, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        f = add_job(ready, False)
        assert f["available"] is False and f["missing"] == [features.PROVIDER_KEY]
        assert f["who"] == "you"
        assert f["message"] == ("No LLM provider configured. Use ⚙ Setup → Local evaluation "
                                "to pick one, or add an API key to .env.")

    def test_no_provider_hosted_is_the_admins(self, ready, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        f = add_job(ready, True)
        assert f["who"] == "admin" and f["message"].startswith("This server has no AI provider")
        assert ASK in f["message"]

    def test_a_chosen_provider_with_no_key(self, ready, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        monkeypatch.setenv("BATCH_PROVIDER", "anthropic")
        f = add_job(ready, False)
        assert f["missing"] == [features.PROVIDER_KEY]
        assert "ANTHROPIC_API_KEY" in f["message"] and "Setup" in f["message"]

    def test_an_unknown_provider_is_not_configured(self, ready, monkeypatch):
        monkeypatch.setenv("BATCH_PROVIDER", "nonesuch")
        f = add_job(ready, False)
        assert f["available"] is False and f["missing"] == [features.PROVIDER_KEY]
        assert "'nonesuch'" in f["message"]

    def test_ollama_needs_no_key(self, ready, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY")
        monkeypatch.setenv("BATCH_PROVIDER", "ollama")
        assert add_job(ready, True)["available"] is True

    @pytest.mark.parametrize("hosted, who", [(False, "you"), (True, "admin")])
    def test_a_missing_sdk(self, ready, monkeypatch, hosted, who):
        monkeypatch.setattr(batch_evaluate, "provider_sdk_missing", lambda p: "google.genai")
        f = add_job(ready, hosted)
        assert f["available"] is False and f["missing"] == [features.PROVIDER_SDK]
        assert f["who"] == who and "google.genai" in f["message"]

    def test_the_sdk_is_asked_about_the_detected_provider(self, ready, monkeypatch):
        asked = []
        monkeypatch.setattr(batch_evaluate, "provider_sdk_missing",
                            lambda p: asked.append(p) or None)
        add_job(ready, False)
        assert asked == ["gemini"]


class TestCandidateProfile:
    @pytest.mark.parametrize("rel", ["cv.md", "config/profile.yml"])
    def test_either_file_is_enough(self, ready, rel):
        (ready / "cv.md").unlink()
        (ready / rel).parent.mkdir(parents=True, exist_ok=True)
        (ready / rel).write_text("something", encoding="utf-8")
        assert add_job(ready, False)["available"] is True

    def test_whitespace_is_not_a_profile(self, ready):
        (ready / "cv.md").write_text("  \n\n ", encoding="utf-8")
        assert add_job(ready, False)["missing"] == [features.CANDIDATE_PROFILE]

    def test_an_unreadable_file_is_not_a_profile(self, ready):
        (ready / "cv.md").unlink()
        (ready / "cv.md").mkdir()                     # IsADirectoryError on read
        assert add_job(ready, False)["missing"] == [features.CANDIDATE_PROFILE]

    def test_locally_it_points_at_setup(self, ready):
        (ready / "cv.md").unlink()
        f = add_job(ready, False)
        assert f["who"] == "you"
        assert f["message"] == ("cv.md and profile.yml not found in career-ops. Complete "
                                "the Setup wizard first.")

    def test_hosted_it_is_the_admins(self, ready):
        """The wizard does not run on the hosted page yet, so even the
        person's own profile is something only the admin can put there."""
        (ready / "cv.md").unlink()
        f = add_job(ready, True)
        assert f["who"] == "admin"
        assert f["message"] == ("Your profile isn't on this server yet. Ask whoever runs "
                                "this server to set it up.")


class TestRequests:
    @pytest.mark.parametrize("hosted", [False, True])
    def test_no_requests_makes_it_paste_only(self, ready, monkeypatch, hosted):
        monkeypatch.setattr(features, "_importable", lambda module: module != "requests")
        f = add_job(ready, hosted)
        assert f["available"] is True and f["paste_only"] is True
        assert f["missing"] == [features.REQUESTS] and f["message"] == ""

    def test_the_hosted_sentence_is_the_routes(self, monkeypatch):
        monkeypatch.setattr(features, "_importable", lambda module: False)
        assert features.link_gap(hosted=True).message == features.NO_LINKS

    def test_importable_does_not_import(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "requests", None)
        assert features._importable("requests") is False
        assert features._importable("no_such_module_anywhere") is False
        assert features._importable("json") is True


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
        assert f["available"] is False and f["missing"] == [code] and f["who"] == "admin"
        assert f["message"].startswith("This server can't add jobs to your board yet (")
        assert f["message"].endswith(f"{ASK}.")
        assert features._MERGE_NEEDS[code] in f["message"]

    @pytest.mark.parametrize("code", list(CASES))
    def test_locally_each_one_is_listed_and_does_not_block(self, ready, monkeypatch, code):
        self.CASES[code](ready, monkeypatch)
        f = add_job(ready, False)
        assert f["available"] is True and f["missing"] == [code] and f["message"] == ""

    def test_node_is_looked_up_on_path(self, ready, monkeypatch):
        asked = []
        monkeypatch.setattr(features.shutil, "which", lambda name, *a, **k: asked.append(name))
        add_job(ready, False)
        assert asked == ["node"]


class TestOrder:
    def test_the_first_blocker_is_the_one_told(self, co, monkeypatch):
        """Nothing is ready: the provider is named first, as the route refuses
        it first, and every gap is still listed."""
        monkeypatch.setattr(features, "_importable", lambda module: False)
        monkeypatch.setattr(features.shutil, "which", lambda *a, **k: None)
        f = add_job(co, True)
        assert f["missing"] == [features.PROVIDER_KEY, features.CANDIDATE_PROFILE,
                                features.REQUESTS, features.NODE,
                                features.CAREER_OPS_CHECKOUT, features.CAREER_OPS_DEPS]
        assert f["message"].startswith("This server has no AI provider")
        assert f["paste_only"] is True

    def test_profile_before_merge(self, ready):
        (ready / "cv.md").unlink()
        (ready / "node_modules").rmdir()
        assert add_job(ready, True)["message"].startswith("Your profile isn't on this server")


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

    def test_importable_without_its_optional_dependencies(self):
        """`hosted check` imports this to name what a board is missing, so it
        must import on a board missing all of it. A fresh interpreter, because
        conftest has imported the server, yaml and the SDKs into this one."""
        probe = ("import sys\n"
                 "for m in ('fastapi', 'pydantic', 'starlette', 'markdown', 'yaml', "
                 "'requests', 'urllib3', 'dotenv', 'anthropic', 'openai', 'google'):\n"
                 "    sys.modules[m] = None\n"
                 "import tempfile, pathlib\n"
                 "from pipeline.app import features\n"
                 "r = features.report(pathlib.Path(tempfile.mkdtemp()), hosted=True)\n"
                 "assert r['add_job']['paste_only'] is True, r\n"
                 "assert 'pipeline.handoff' not in sys.modules\n")
        res = subprocess.run([sys.executable, "-c", probe], cwd=ROOT,
                             capture_output=True, text=True)
        assert res.returncode == 0, res.stderr


def test_hosted_check_reads_the_real_report(ready, tmp_path, monkeypatch, capsys):
    """The admin's view prints the same answer: pipeline/hosted.py was written
    against this signature, and only a call through it holds the two together."""
    from pipeline import hosted
    monkeypatch.setenv("CAREER_OPS_PATH", str(ready))
    (ready / "cv.md").unlink()
    assert hosted.check(tmp_path, strict=True) == 1
    out = capsys.readouterr().out
    assert out.strip() == ("add_job: not ready — Your profile isn't on this server yet. "
                           "Ask whoever runs this server to set it up.")
