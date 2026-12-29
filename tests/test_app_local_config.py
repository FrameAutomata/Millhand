"""Local-config endpoint: writing eval/tailoring provider config + API keys to
the local .env (never to profile.yml or GitHub Secrets), with immediate
os.environ effect so the running server picks changes up without a restart."""
import importlib
import os
from pathlib import Path

import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A reloaded server whose ROOT (and thus .env) points at a temp dir, with a
    clean provider env so each test starts from a known, isolated state.

    save_local_config mutates os.environ directly (so changes take effect without a
    restart) — and monkeypatch can't undo a write to a key that started absent. So
    snapshot the whole environ here and restore it on teardown, otherwise written
    config leaks into later tests."""
    co = tmp_path / "career-ops"
    (co / "data").mkdir(parents=True)
    monkeypatch.setenv("CAREER_OPS_PATH", str(co))
    from pipeline.app import server
    importlib.reload(server)                         # re-runs load_dotenv(real .env)...
    monkeypatch.setattr(server, "ROOT", tmp_path)    # .env writes land in tmp_path/.env
    for k in ("TAILOR_PROVIDER", "TAILOR_MODEL"):
        monkeypatch.delenv(k, raising=False)         # ...so clear the real models it pulled in
    snapshot = dict(os.environ)
    yield TestClient(server.app, base_url="http://localhost"), tmp_path, server
    os.environ.clear()
    os.environ.update(snapshot)


def _post(client, **fields):
    return client.post("/api/onboard/local-config", json=fields)


class TestEvalProviderKey:
    """The eval provider's own API key goes to .env via the local-config endpoint —
    the path the Local-settings panel uses to add e.g. DEEPSEEK_API_KEY."""

    def test_writes_eval_provider_api_key(self, env):
        client, root, server = env
        r = _post(client, batch_provider="deepseek", api_key="sk-ds-eval")
        assert r.status_code == 200
        assert "DEEPSEEK_API_KEY=sk-ds-eval" in (root / ".env").read_text(encoding="utf-8")

    def test_api_key_without_provider_is_rejected_not_dropped(self, env):
        # Review bug: with the provider select on "auto-detect" (value ""), a
        # pasted key returned {"ok": true} while silently writing nothing.
        client, root, server = env
        r = _post(client, batch_provider="", api_key="sk-orphan")
        assert r.status_code == 400
        assert "provider" in r.json()["detail"].lower()
        # Rejected before any write — .env either untouched or never created.
        env_file = root / ".env"
        assert not env_file.exists() or "sk-orphan" not in env_file.read_text(encoding="utf-8")

    def test_tailor_key_without_tailor_provider_is_rejected(self, env):
        client, root, server = env
        r = _post(client, tailor_provider="", tailor_api_key="sk-orphan-tailor")
        assert r.status_code == 400
        env_file = root / ".env"
        assert not env_file.exists() or "sk-orphan-tailor" not in env_file.read_text(encoding="utf-8")


class TestTailorConfig:
    """Separate evaluation vs tailoring models/providers, set from the UI: writes
    TAILOR_PROVIDER/TAILOR_MODEL (+ the tailor provider's key) to .env; the config
    GET reports them so the form can pre-fill."""

    def test_writes_tailor_provider_and_model(self, env):
        client, root, server = env
        r = _post(client, tailor_provider="anthropic", tailor_model="claude-x")
        assert r.status_code == 200
        envtext = (root / ".env").read_text(encoding="utf-8")
        assert "TAILOR_PROVIDER=anthropic" in envtext
        assert "TAILOR_MODEL=claude-x" in envtext

    def test_writes_tailor_provider_api_key(self, env):
        client, root, server = env
        _post(client, tailor_provider="anthropic", tailor_api_key="sk-ant-xyz")
        envtext = (root / ".env").read_text(encoding="utf-8")
        assert "ANTHROPIC_API_KEY=sk-ant-xyz" in envtext

    def test_get_reports_tailor_config(self, env, monkeypatch):
        client, root, server = env
        monkeypatch.setenv("TAILOR_PROVIDER", "anthropic")
        monkeypatch.setenv("TAILOR_MODEL", "claude-x")
        cur = client.get("/api/onboard/providers").json()["current"]
        assert cur["tailor_provider"] == "anthropic"
        assert cur["tailor_model"] == "claude-x"


class TestHandoffOutDir:
    """The browser-agent handoff directory is configured from the wizard (not a
    hand-edited .env): the endpoint writes HANDOFF_OUT_DIR and bootstraps the dir
    (creates it + seeds the agent README)."""

    def test_writes_handoff_out_dir_and_seeds_readme(self, env):
        client, root, server = env
        target = root / "AutoApply Home Folder"      # a path WITH a space (the real case)
        r = _post(client, handoff_out_dir=str(target))
        assert r.status_code == 200
        # Round-trips through .env intact (space and all).
        assert dotenv_values(root / ".env")["HANDOFF_OUT_DIR"] == str(target)
        assert os.environ["HANDOFF_OUT_DIR"] == str(target)   # live, no restart
        # The directory is created + seeded with the agent instructions README.
        from pipeline import handoff
        assert (target / handoff.HANDOFF_README).exists()

    def test_blank_clears_handoff_out_dir(self, env):
        client, root, server = env
        _post(client, handoff_out_dir=str(root / "agent"))
        _post(client, handoff_out_dir="")                     # clear it
        assert "HANDOFF_OUT_DIR" not in dotenv_values(root / ".env")
        assert "HANDOFF_OUT_DIR" not in os.environ

    def test_get_reports_handoff_out_dir(self, env, monkeypatch):
        client, root, server = env
        monkeypatch.setenv("HANDOFF_OUT_DIR", r"C:\agent\home")
        cur = client.get("/api/onboard/providers").json()["current"]
        assert cur["handoff_out_dir"] == r"C:\agent\home"

    def test_uncreatable_handoff_dir_does_not_500(self, env):
        # A path that can't be created (here: a file, not a dir) must not 500 and
        # must still persist to .env — the seed is best-effort.
        client, root, server = env
        badfile = root / "not-a-dir"
        badfile.write_text("x", encoding="utf-8")
        r = _post(client, handoff_out_dir=str(badfile))
        assert r.status_code == 200
        assert r.json().get("warning")                                # reported, not swallowed
        assert dotenv_values(root / ".env")["HANDOFF_OUT_DIR"] == str(badfile)


class TestAbsentFieldsAreLeftAlone:
    """The wizard's Provider step posts here on the way past step 5 with only
    its OWN fields, and a blank string means "unset the key" — so a `str = ""`
    default on the Local step's fields made walking FORWARD through the wizard
    wipe a cross-provider tailoring model and a handoff folder the user had
    already set. Only the screen that shows a field may clear it, and it clears
    it by sending "" (pinned by TestHandoffOutDir::test_blank_clears... above).
    """

    def test_absent_tailor_fields_survive_another_screens_save(self, env):
        client, root, server = env
        _post(client, tailor_provider="anthropic", tailor_model="claude-x")
        r = _post(client, batch_provider="gemini", batch_model="gemini-x")
        assert r.status_code == 200
        assert "TAILOR_PROVIDER" not in r.json()["updated"]
        envv = dotenv_values(root / ".env")
        assert envv["TAILOR_PROVIDER"] == "anthropic"
        assert envv["TAILOR_MODEL"] == "claude-x"

    def test_absent_handoff_dir_survives_another_screens_save(self, env):
        client, root, server = env
        target = root / "agent home"
        _post(client, handoff_out_dir=str(target))
        r = _post(client, batch_provider="gemini")
        assert r.status_code == 200
        assert "HANDOFF_OUT_DIR" not in r.json()["updated"]
        assert dotenv_values(root / ".env")["HANDOFF_OUT_DIR"] == str(target)


class TestGeminiLimits:
    """The user's own AI Studio numbers, saved from the wizard.

    These go to a JSON file rather than .env because the shape is a per-model
    table; flattening it would need one env var per model per dimension. The
    endpoint validates through the same parser a run reads by, so the wizard
    can't persist a row that would be silently declined later.
    """

    @pytest.fixture(autouse=True)
    def _limits_file(self, tmp_path, monkeypatch):
        from pipeline import gemini_limits
        monkeypatch.setenv("GEMINI_LIMITS_FILE", str(tmp_path / "gl.json"))
        gemini_limits._override_cache.clear()
        yield
        gemini_limits._override_cache.clear()

    def test_saves_and_reports_back(self, env):
        client, root, server = env
        r = _post(client, batch_provider="gemini", gemini_free_tier=True,
                  gemini_limits={"gemini-3.1-flash-lite": {"rpm": 15, "tpm": 250000, "rpd": 1000}})
        assert r.status_code == 200
        assert "GEMINI_LIMITS" in r.json()["updated"]
        # The run-time view now carries the user's number, not the baked 500.
        from pipeline import gemini_limits
        assert gemini_limits.effective_limits()["gemini-3.1-flash-lite"]["rpd"] == 1000
        # And the wizard reads it back as the user's own.
        got = client.get("/api/onboard/providers").json()["current"]
        assert got["gemini_limits_user"]["gemini-3.1-flash-lite"]["rpd"] == 1000
        assert got["gemini_limits"]["gemini-3.1-flash-lite"]["rpd"] == 1000

    def test_absent_field_leaves_saved_limits_alone(self, env):
        client, root, server = env
        _post(client, batch_provider="gemini", gemini_limits={"m": {"rpm": 1, "rpd": 9}})
        # A later save that doesn't mention limits (e.g. the user only changed the
        # CLI) must not wipe them — omission is "no opinion", not "clear".
        r = _post(client, batch_provider="gemini")
        assert r.status_code == 200
        assert "GEMINI_LIMITS" not in r.json()["updated"]
        from pipeline import gemini_limits
        assert gemini_limits.user_limits()["m"]["rpd"] == 9

    def test_absent_free_tier_leaves_the_flag_alone(self, env):
        """Two screens post to this endpoint. The Provider step sends the
        checkbox only while its row is VISIBLE — hidden for a non-Gemini CLOUD
        provider — and the Local step never sends it at all. An explicit
        `false` from either would unset conforming for a user whose cloud runs
        on OpenAI while their local eval and tailoring run on a free Gemini
        key, with no control left anywhere to turn it back on. Omission means
        "didn't mention it"."""
        client, root, server = env
        _post(client, batch_provider="gemini", gemini_free_tier=True)
        assert dotenv_values(root / ".env")["GEMINI_FREE_TIER"] == "true"
        r = _post(client, batch_provider="openai")          # no mention of the flag
        assert r.status_code == 200
        assert "GEMINI_FREE_TIER" not in r.json()["updated"]
        assert dotenv_values(root / ".env")["GEMINI_FREE_TIER"] == "true"
        assert os.environ["GEMINI_FREE_TIER"] == "true"

    def test_an_explicit_false_still_clears_it(self, env):
        """The screen that SHOWS the box clears it by sending false — omission
        is the only thing that means "leave it alone"."""
        client, root, server = env
        _post(client, batch_provider="gemini", gemini_free_tier=True)
        _post(client, batch_provider="gemini", gemini_free_tier=False)
        assert "GEMINI_FREE_TIER" not in dotenv_values(root / ".env")

    def test_null_row_clears(self, env):
        client, root, server = env
        _post(client, batch_provider="gemini", gemini_limits={"m": {"rpm": 1, "rpd": 9}})
        r = _post(client, batch_provider="gemini", gemini_limits={"m": None})
        assert r.status_code == 200
        from pipeline import gemini_limits
        assert gemini_limits.user_limits() == {}

    def test_invalid_row_is_a_400_not_a_silent_drop(self, env):
        client, root, server = env
        r = _post(client, batch_provider="gemini",
                  gemini_limits={"m": {"rpm": 0, "rpd": 10}})
        assert r.status_code == 400
        assert "rpm and rpd" in r.json()["detail"]
        from pipeline import gemini_limits
        assert gemini_limits.user_limits() == {}


class TestControlCharactersAreRefused:
    """set_key(..., quote_mode="never") writes a value verbatim, so a line break
    inside one adds a line of the sender's choosing to .env — NODE_OPTIONS,
    say — which load_dotenv honours on the next start. Any control character
    is refused before anything is written, the field is named and the value is
    never repeated back."""

    # What a line break would smuggle in; never in a response or on disk.
    INJECTED = "NODE_OPTIONS=--require=/tmp/x.js"
    # A valid value beside each field where the route would otherwise refuse
    # for another reason, so the control character is the only thing wrong.
    COMPANIONS = {"api_key": {"batch_provider": "gemini"},
                  "tailor_api_key": {"tailor_provider": "anthropic"}}
    VALID = {"batch_provider": "gemini", "batch_model": "gemini-x", "batch_cli": "opencode",
             "api_key": "sk-abc", "tailor_provider": "anthropic", "tailor_model": "claude-x",
             "tailor_api_key": "sk-tailor", "handoff_out_dir": "agent-home",
             "handoff_submit_policy": "stop-before-submit"}

    @staticmethod
    def _string_fields(server):
        """Every field a request can carry a string in — derived from the
        model, so a field added later is covered without editing this list."""
        import typing
        return sorted(name for name, info in server.LocalConfigRequest.model_fields.items()
                      if info.annotation is str or str in typing.get_args(info.annotation))

    def test_every_field_that_reaches_env_is_a_string_field(self, env):
        """The ones _set writes today, so the derived list cannot quietly miss one."""
        client, root, server = env
        assert set(self.VALID) <= set(self._string_fields(server))

    @pytest.mark.parametrize("char", ["\n", "\r", "\r\n", "\x00", "\t", "\x1b", "\x7f"])
    def test_a_control_character_in_any_field_is_refused(self, env, char):
        client, root, server = env
        for field in self._string_fields(server):
            value = f"{self.VALID.get(field, 'x')}{char}{self.INJECTED}"
            r = _post(client, **{**self.COMPANIONS.get(field, {}), field: value})
            assert r.status_code == 400, (field, repr(char), r.text)
            detail = r.json()["detail"]
            assert field in detail
            assert "NODE_OPTIONS" not in detail and "require" not in detail
            assert not (root / ".env").exists(), f"{field}: something was written"
            assert os.environ.get("NODE_OPTIONS") != "--require=/tmp/x.js"

    def test_one_bad_field_saves_nothing_from_the_others(self, env):
        client, root, server = env
        r = _post(client, batch_provider="gemini", batch_model="gemini-x",
                  api_key=f"sk-abc\n{self.INJECTED}")
        assert r.status_code == 400
        assert not (root / ".env").exists()
        assert os.environ.get("BATCH_MODEL") != "gemini-x"

    def test_a_trailing_newline_from_a_paste_is_fine(self, env):
        """The value _set writes is the stripped one, so a key copied with its
        line ending is still one line on disk."""
        client, root, server = env
        r = _post(client, batch_provider="gemini", api_key="sk-abc\r\n")
        assert r.status_code == 200, r.text
        text = (root / ".env").read_text(encoding="utf-8")
        assert "GEMINI_API_KEY=sk-abc\n" in text
        assert dotenv_values(root / ".env")["GEMINI_API_KEY"] == "sk-abc"


# ── a hosted board's owner ───────────────────────────────────────────────────

OWNER_LOGIN = "octo-cat"


@pytest.fixture
def owner_env(env, monkeypatch):
    """`env`, posted to as a hosted board's owner: LAN mode with the board's
    password, owner mode, and the login the signing-in proxy sets. The
    deployment's own environment is stood in (`_ENV_BEFORE_DOTENV`) so a test
    says which names whoever runs the server set."""
    import base64
    client, root, server = env
    monkeypatch.setenv(server.UI_LAN_ENV, "1")
    monkeypatch.setenv(server.UI_PASSWORD_ENV, "pw")
    monkeypatch.setenv(server.UI_ALLOWED_HOSTS_ENV, "testserver")
    monkeypatch.setenv(server.UI_REMOTE_OWNER_ENV, OWNER_LOGIN)
    monkeypatch.setattr(server, "_ENV_BEFORE_DOTENV", frozenset())
    for name in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY", "BATCH_PROVIDER", "BATCH_MODEL"):
        monkeypatch.delenv(name, raising=False)
    auth = "Basic " + base64.b64encode(b"x:pw").decode()
    owner = TestClient(server.app, client=("192.168.1.20", 5000),
                       headers={"Authorization": auth, server.OWNER_LOGIN_HEADER: OWNER_LOGIN})
    return owner, root, server


def _dotenv(root):
    path = root / ".env"
    return dotenv_values(path) if path.exists() else {}


class TestAgentCliProvider:
    """claude-code (#299) has no key: it signs in with a person's own plan."""

    @pytest.mark.parametrize("field", ["batch_provider", "tailor_provider"])
    def test_it_can_be_chosen(self, env, field):
        client, root, server = env
        r = _post(client, **{field: "claude-code"})
        assert r.status_code == 200, r.text
        assert "claude-code" in (root / ".env").read_text(encoding="utf-8")

    @pytest.mark.parametrize("fields", [
        {"batch_provider": "claude-code", "api_key": "sk-x"},
        {"tailor_provider": "claude-code", "tailor_api_key": "sk-x"}])
    def test_a_key_for_it_is_refused_not_dropped(self, env, fields):
        client, root, server = env
        r = _post(client, **fields)
        assert r.status_code == 400
        assert "takes no API key" in r.json()["detail"]
        assert not (root / ".env").exists()

    @pytest.mark.parametrize("field", ["batch_provider", "tailor_provider"])
    def test_a_hosted_owner_cannot_choose_it(self, owner_env, field):
        client, root, server = owner_env
        r = _post(client, **{field: "claude-code"})
        assert r.status_code == 400
        assert r.json()["detail"].startswith("Claude Code runs on this server's own machine")
        assert _dotenv(root) == {}


class TestTheProviderStepKeepsThisMachinesProvider:
    """The wizard's Provider step names the CLOUD's provider. One that only
    runs on this machine stays chosen when that step is walked again."""

    CLOUD = {"batch_provider": "gemini", "batch_model": "gemini-x", "api_key": "sk-g"}

    def _choose(self, monkeypatch, provider):
        monkeypatch.setenv("BATCH_PROVIDER", provider)
        monkeypatch.setenv("BATCH_MODEL", "my-model")

    @pytest.mark.parametrize("chosen", ["claude-code", "ollama"])
    def test_it_stays(self, env, monkeypatch, chosen):
        client, root, server = env
        self._choose(monkeypatch, chosen)
        r = _post(client, keep_this_machine=True, **self.CLOUD)
        assert r.status_code == 200, r.text
        assert (os.environ["BATCH_PROVIDER"], os.environ["BATCH_MODEL"]) == (chosen, "my-model")
        written = dotenv_values(root / ".env")
        assert written["GEMINI_API_KEY"] == "sk-g"      # the cloud's key is still saved
        assert "BATCH_PROVIDER" not in written and "BATCH_MODEL" not in written
        assert "stay on" in r.json()["warning"]
        assert r.json()["skipped"] == []                # so Next moves on

    @pytest.mark.parametrize("chosen, from_step", [("claude-code", False), ("groq", True)])
    def test_the_local_step_and_an_api_provider_change(self, env, monkeypatch, chosen,
                                                      from_step):
        client, root, server = env
        self._choose(monkeypatch, chosen)
        r = _post(client, keep_this_machine=from_step, **self.CLOUD)
        assert r.status_code == 200, r.text
        assert dotenv_values(root / ".env")["BATCH_PROVIDER"] == "gemini"
        assert r.json()["warning"] == ""

    def test_a_hosted_owner_is_not_held_to_it(self, owner_env, monkeypatch):
        client, root, server = owner_env
        self._choose(monkeypatch, "claude-code")        # a laptop's .env, copied over
        r = _post(client, keep_this_machine=True, **self.CLOUD)
        assert r.status_code == 200, r.text
        assert _dotenv(root)["BATCH_PROVIDER"] == "gemini"

    def test_the_provider_step_says_it_is_one(self):
        page = (Path(__file__).resolve().parent.parent / "pipeline" / "app" / "static"
                / "onboard.js").read_text(encoding="utf-8")
        step = page[page.index("async function saveProviderStep()"):
                    page.index("async function goNext()")]
        assert "keep_this_machine: true" in step
        assert page.count("keep_this_machine") == 1     # the Local step may change it


class TestOwnerLocalConfig:
    """What a hosted owner's wizard may set on the board: the keys and the
    model choices. Where the server runs or writes something is its admin's,
    and the admin's own key stays in charge on the board."""

    # The sentence's opening is spelled out rather than derived from
    # _OWNER_REFUSED_FIELDS: deriving it with str.capitalize() agreed with a
    # builder that lowercased "CLI" and "Submit".
    @pytest.mark.parametrize("field, value, opening", [
        ("batch_cli", "claude", "The agent CLI can't be changed"),
        ("handoff_out_dir", "/srv/elsewhere",
         "The browser-agent handoff folder can't be changed"),
        ("handoff_submit_policy", "submit-all",
         "What the agent does at Submit can't be changed")])
    def test_a_servers_setting_is_refused_with_nothing_written(self, owner_env, field, value,
                                                               opening):
        client, root, server = owner_env
        r = _post(client, batch_provider="gemini", api_key="persons-key", **{field: value})
        assert r.status_code == 400
        assert r.json()["detail"].startswith(opening)
        assert "Nothing was saved" in r.json()["detail"]
        assert _dotenv(root) == {} and "GEMINI_API_KEY" not in os.environ

    def test_two_refused_fields_keep_their_own_case(self, owner_env):
        client, root, server = owner_env
        r = _post(client, batch_cli="opencode", handoff_submit_policy="submit-all")
        assert r.status_code == 400
        assert r.json()["detail"].startswith(
            "The agent CLI and what the agent does at Submit can't be changed")
        assert "sets them" in r.json()["detail"]
        assert _dotenv(root) == {}

    @pytest.mark.parametrize("field", ["batch_provider", "tailor_provider"])
    def test_ollama_is_refused(self, owner_env, field):
        client, root, server = owner_env
        r = _post(client, **{field: "ollama"})
        assert r.status_code == 400 and "Ollama" in r.json()["detail"]
        assert _dotenv(root) == {}

    def test_the_provider_steps_own_post_is_accepted(self, owner_env):
        """It sends `batch_cli: ""` on the way past, which asks for nothing."""
        client, root, server = owner_env
        r = _post(client, batch_provider="gemini", batch_model="gemini-x", batch_cli="",
                  api_key="persons-key")
        assert r.status_code == 200, r.text
        assert _dotenv(root) == {"GEMINI_API_KEY": "persons-key", "BATCH_PROVIDER": "gemini",
                                 "BATCH_MODEL": "gemini-x"}
        assert os.environ["GEMINI_API_KEY"] == "persons-key"
        assert r.json()["kept"] == [] and r.json()["skipped"] == [] and not r.json()["warning"]

    def test_the_admins_key_stays_in_charge(self, owner_env, monkeypatch):
        """Written to .env, so it takes over if the admin ever removes theirs
        (millhand-key --remove restarts the board), but not into this process,
        where it would replace the admin's until the next restart quietly put
        it back."""
        client, root, server = owner_env
        monkeypatch.setenv("GEMINI_API_KEY", "admins-key")
        monkeypatch.setattr(server, "_ENV_BEFORE_DOTENV", frozenset({"GEMINI_API_KEY"}))
        r = _post(client, batch_provider="gemini", batch_model="gemini-x",
                  api_key="persons-key")
        assert r.status_code == 200, r.text
        assert os.environ["GEMINI_API_KEY"] == "admins-key"
        assert _dotenv(root)["GEMINI_API_KEY"] == "persons-key"
        body = r.json()
        assert body["kept"] == ["GEMINI_API_KEY"]
        assert body["warning"].startswith("This board keeps using the Gemini key whoever runs "
                                          "this server set")
        assert "persons-key" not in body["warning"] and "admins-key" not in body["warning"]
        # The board has a Gemini key, so the choice is the person's to make.
        assert os.environ["BATCH_PROVIDER"] == "gemini"

    def test_another_setting_the_admin_set_is_kept_too(self, owner_env, monkeypatch):
        client, root, server = owner_env
        monkeypatch.setenv("GEMINI_API_KEY", "admins-key")
        monkeypatch.setenv("BATCH_MODEL", "admins-model")
        monkeypatch.setattr(server, "_ENV_BEFORE_DOTENV",
                            frozenset({"GEMINI_API_KEY", "BATCH_MODEL"}))
        r = _post(client, batch_provider="gemini", batch_model="persons-model")
        assert os.environ["BATCH_MODEL"] == "admins-model"
        assert r.json()["kept"] == ["BATCH_MODEL"]
        assert "keeps the model whoever runs this server set" in r.json()["warning"]

    def test_no_key_for_the_provider_keeps_the_boards_choice(self, owner_env, monkeypatch):
        """The Provider step posts the cloud's provider on the way past, with
        no key when the repo already has one. A board that runs on the admin's
        Anthropic key must not be pointed at Gemini, which it has no key for."""
        client, root, server = owner_env
        monkeypatch.setenv("ANTHROPIC_API_KEY", "admins-key")
        monkeypatch.setenv("BATCH_PROVIDER", "anthropic")
        r = _post(client, batch_provider="gemini", batch_model="gemini-x")
        assert r.status_code == 200, r.text
        assert os.environ["BATCH_PROVIDER"] == "anthropic"
        assert "BATCH_PROVIDER" not in _dotenv(root) and "BATCH_MODEL" not in _dotenv(root)
        assert r.json()["skipped"] == ["BATCH_PROVIDER", "BATCH_MODEL"]
        assert r.json()["warning"] == ("This board has no Gemini key, so its AI provider "
                                       "wasn't changed. Type your Gemini key on this step to "
                                       "use Gemini on the board too.")

    def test_a_key_typed_now_is_a_key_the_board_has(self, owner_env):
        client, root, server = owner_env
        r = _post(client, batch_provider="anthropic", api_key="persons-key")
        assert r.json()["skipped"] == [] and os.environ["BATCH_PROVIDER"] == "anthropic"

    def test_a_tailoring_provider_without_a_key_is_skipped_too(self, owner_env, monkeypatch):
        client, root, server = owner_env
        monkeypatch.setenv("GEMINI_API_KEY", "admins-key")
        r = _post(client, batch_provider="gemini", tailor_provider="anthropic",
                  tailor_model="claude-x")
        assert r.json()["skipped"] == ["TAILOR_PROVIDER", "TAILOR_MODEL"]
        assert "TAILOR_PROVIDER" not in _dotenv(root)

    def test_a_blank_gemini_model_is_the_free_tiers_recommendation(self, owner_env):
        """As the cloud's is (onboard_submit): the provider default is a model
        with ~20 requests a day on a free key, which every AI feature on the
        board would share."""
        from pipeline import gemini_limits
        client, root, server = owner_env
        r = _post(client, batch_provider="gemini", batch_model="", api_key="persons-key")
        assert r.status_code == 200
        recommended = gemini_limits.batch_recommendation()
        assert recommended and _dotenv(root)["BATCH_MODEL"] == recommended
        assert os.environ["BATCH_MODEL"] == recommended

    def test_locally_nothing_changes(self, env, monkeypatch):
        """Outside owner mode a typed key replaces whatever the process had —
        the same provider's key, from the shell this server started in — a
        blank Gemini model stays blank, and every setting is the person's."""
        client, root, server = env
        monkeypatch.setenv("GEMINI_API_KEY", "shell-key")
        monkeypatch.setattr(server, "_ENV_BEFORE_DOTENV", frozenset({"GEMINI_API_KEY"}))
        r = _post(client, batch_provider="gemini", batch_cli="claude", api_key="typed-key")
        assert r.status_code == 200 and r.json()["kept"] == [] and r.json()["skipped"] == []
        assert os.environ["GEMINI_API_KEY"] == "typed-key"
        assert _dotenv(root)["GEMINI_API_KEY"] == "typed-key"
        assert os.environ["BATCH_CLI"] == "claude" and "BATCH_MODEL" not in os.environ
