"""Tests for pipeline/app/onboard.py.

Pure mapping/parsing logic runs everywhere; the node round-trip and pdfplumber
extraction are guarded so the suite still passes without node / pdfplumber.
"""

import base64
import functools
import json
import os
import re
import shutil
import stat
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

from pipeline import daily_digest
from pipeline.agent_cli import AGENT_CLIS, APPLY_ONLY_LABEL
from pipeline.app import onboard
from pipeline.handoff import SUBMIT_POLICIES
from pipeline.sites import SUPPORTED_SITES

# The seven form fields #227 retired, with what a stale tab would post for them —
# spelled out rather than read off onboard.RETIRED_FORM_FIELDS, since iterating
# the constant would pass if it were emptied. tests/test_app_server.py shares it.
RETIRED_FORM_VALUES = {
    "eeo_gender": "Female", "eeo_race": "Asian",
    "eeo_veteran": "I am a protected veteran",
    "eeo_disability": "Yes, I have a disability",
    "data_processing_consent": "yes", "save_answers": "yes", "share_answers": "yes",
}
# The four answers: unlike "yes", none can turn up in a payload by coincidence.
RETIRED_ANSWERS = tuple(v for v in RETIRED_FORM_VALUES.values() if v != "yes")


@pytest.fixture
def html():
    """The onboarding wizard's static markup, for the drift checks below."""
    root = Path(__file__).resolve().parent.parent
    return (root / "pipeline" / "app" / "static" / "onboard.html").read_text(encoding="utf-8")


@functools.cache
def _node_deps_available() -> bool:
    """True only if node AND the npm packages setup-profile.mjs imports
    (yaml, pdf-parse) resolve: setup installs them, and so does tests.yml."""
    if shutil.which("node") is None:
        return False
    repo = Path(__file__).resolve().parent.parent
    try:
        r = subprocess.run(
            ["node", "-e", "require.resolve('yaml'); require.resolve('pdf-parse')"],
            cwd=str(repo), capture_output=True, timeout=15,
        )
        return r.returncode == 0
    except Exception:
        return False


# Set to "1" by tests.yml. The tests that run the real generator skip on a
# machine without the packages, which in CI meant they never ran (#236): with
# this set they run whatever is installed, so a missing package fails them. Its
# own name rather than MILLHAND_REQUIRE_CONTRACT (tests/conftest.py), which would
# fail the career-ops modules tests.yml has no checkout for.
REQUIRE_NPM_ENV = "MILLHAND_REQUIRE_NPM_PACKAGES"


def _skip_generator_tests() -> bool:
    return os.environ.get(REQUIRE_NPM_ENV) != "1" and not _node_deps_available()


needs_npm_packages = pytest.mark.skipif(
    _skip_generator_tests(),
    reason="node or setup-profile.mjs's npm packages are not installed (`npm ci --ignore-scripts`)")


class TestParseLocations:
    @pytest.mark.parametrize("text,expected", [
        ("", []),
        ("Dallas, TX", ["Dallas, TX"]),
        ("US Remote, Dallas, TX, Fort Worth, TX",
         ["US Remote", "Dallas, TX", "Fort Worth, TX"]),
        ("Toronto, ON, Montreal, QC", ["Toronto, ON", "Montreal, QC"]),
        ("London, UK", ["London, UK"]),
        ("Remote", ["Remote"]),
    ])
    def test_keeps_city_state_pairs(self, text, expected):
        assert onboard.parse_locations(text) == expected


class TestInferCountry:
    @pytest.mark.parametrize("loc,country", [
        ("Dallas, TX", "USA"),
        ("Toronto, ON", "Canada"),
        ("London, UK", "UK"),
        ("Sydney, Australia", "Australia"),
        ("US Remote", "USA"),
        ("somewhere weird", "USA"),  # safe default
    ])
    def test_infer(self, loc, country):
        assert onboard.infer_country(loc) == country

    def test_remote_location_map(self):
        assert onboard.infer_remote_location("Canada") == "Canada"
        assert onboard.infer_remote_location("USA") == "United States"
        assert onboard.infer_remote_location("UK") == "United Kingdom"


class TestBuildOnboardingJson:
    def test_maps_form_and_marks_remote_vs_local(self):
        form = {
            "name": "Jane Dev",
            "target_roles": "Senior Full-Stack Engineer, Backend Engineer",
            "negative_roles": "Intern, Manager",
            "comp_target": "$150K",
            "locations": "US Remote, Dallas, TX",
            "distance": "40",
            "hours_old": "48",
            "results_wanted": "100",
            "sites": ["indeed", "linkedin"],
            "include_easy_apply": True,
        }
        payload = onboard.build_onboarding_json(form, resume_text="resume body")
        assert payload["resumeText"] == "resume body"
        assert payload["info"]["name"] == "Jane Dev"
        assert payload["criteria"]["targetRoles"] == ["Senior Full-Stack Engineer", "Backend Engineer"]
        assert payload["criteria"]["negativeRoles"] == ["Intern", "Manager"]
        locs = payload["searchSettings"]["locations"]
        assert locs[0]["isRemote"] is True and locs[0]["location"] == "United States"
        assert locs[1]["isRemote"] is False and locs[1]["distance"] == 40
        assert payload["searchSettings"]["hoursOld"] == 48
        assert payload["searchSettings"]["includeEasyApply"] is True

    def test_maps_the_narrative_headline_and_story(self):
        n = onboard.build_onboarding_json(
            {"headline": "Front-desk lead", "exit_story": "Moving into patient access."}, "")["narrative"]
        assert n["headline"] == "Front-desk lead" and n["exitStory"] == "Moving into patient access."

    def test_defaults_when_empty(self):
        payload = onboard.build_onboarding_json({}, resume_text="")
        # No locations -> a single US-Remote default entry.
        locs = payload["searchSettings"]["locations"]
        assert len(locs) == 1 and locs[0]["isRemote"] is True
        assert payload["searchSettings"]["sites"] == ["indeed", "linkedin"]
        assert payload["searchSettings"]["resultsWanted"] == 100

    def test_unsupported_sites_are_filtered_out(self):
        # A stale saved wizard state (or hand-crafted POST) may still carry the
        # retired boards — they must not reach the generated search config.
        payload = onboard.build_onboarding_json(
            {"sites": ["indeed", "glassdoor", "zip_recruiter", "google"]}, resume_text=""
        )
        assert payload["searchSettings"]["sites"] == ["indeed"]

    def test_only_unsupported_sites_falls_back_to_default(self):
        payload = onboard.build_onboarding_json(
            {"sites": ["glassdoor", "google"]}, resume_text=""
        )
        assert payload["searchSettings"]["sites"] == ["indeed", "linkedin"]


class TestParseResumeInfo:
    SAMPLE = (
        "Jordan Avery\n"
        "+1 (555) 014-2368 | jordan.avery@example.com | Dallas, TX | "
        "linkedin.com/in/jordan-avery | https://github.com/jordanavery | "
        "https://jordanavery.example\n"
        "PROFESSIONAL SUMMARY\nEngineer.\n"
    )

    def test_extracts_all_fields(self):
        info = onboard.parse_resume_info(self.SAMPLE)
        assert info["name"] == "Jordan Avery"
        assert info["email"] == "jordan.avery@example.com"
        assert info["phone"] == "+1 (555) 014-2368"
        assert info["location"] == "Dallas, TX"
        assert info["linkedin"] == "linkedin.com/in/jordan-avery"
        assert info["github"] == "github.com/jordanavery"
        # website = first non-social URL
        assert info["website"] == "https://jordanavery.example"

    def test_website_skips_social_urls(self):
        info = onboard.parse_resume_info("Jane\nhttps://github.com/jane only")
        assert info["website"] is None

    def test_missing_fields_are_none(self):
        info = onboard.parse_resume_info("Just Some Text\nno contacts here")
        assert info["email"] is None and info["phone"] is None
        assert info["name"] == "Just Some Text"

    def test_first_line_with_at_is_not_treated_as_name(self):
        info = onboard.parse_resume_info("me@example.com\nReal Name")
        assert info["name"] is None  # first line has '@'
        assert info["email"] == "me@example.com"


class TestCollectSecretBlobs:
    def test_reads_and_base64s_present_files(self, tmp_path):
        (tmp_path / "config").mkdir()
        (tmp_path / "resumes").mkdir()
        (tmp_path / "career-ops" / "config").mkdir(parents=True)
        (tmp_path / "career-ops" / "modes").mkdir(parents=True)
        (tmp_path / "config" / "search.yml").write_text("searches: []", encoding="utf-8")
        (tmp_path / "resumes" / "resume.txt").write_text("resume", encoding="utf-8")
        (tmp_path / "career-ops" / "cv.md").write_text("# CV", encoding="utf-8")
        (tmp_path / "career-ops" / "config" / "profile.yml").write_text("candidate: {}", encoding="utf-8")
        # PROFILE_MD intentionally absent — it's optional.
        blobs = onboard.collect_secret_blobs(tmp_path)
        assert set(blobs) >= set(onboard.REQUIRED_SECRETS)
        assert "PROFILE_MD_B64" not in blobs
        assert base64.b64decode(blobs["CV_MD_B64"]).decode() == "# CV"

    def test_raises_when_required_missing(self, tmp_path):
        with pytest.raises(onboard.OnboardError, match="search.yml"):
            onboard.collect_secret_blobs(tmp_path)


def _node_workdir(tmp_path) -> Path:
    """An isolated cwd for the real generator — only the example config and
    the empty career-ops dirs it writes into — so a run never touches the
    real config/career-ops."""
    repo = Path(__file__).resolve().parent.parent
    (tmp_path / "config").mkdir()
    shutil.copy(repo / "config" / "search.example.yml", tmp_path / "config" / "search.example.yml")
    (tmp_path / "career-ops" / "config").mkdir(parents=True)
    (tmp_path / "career-ops" / "modes").mkdir(parents=True)
    return tmp_path


@needs_npm_packages
class TestNodeRoundTrip:
    """Guards against the interactive and --from-json paths drifting: run the
    real generator on a fixture and assert the four artifacts appear."""

    def test_from_json_produces_artifacts(self, tmp_path):
        work = _node_workdir(tmp_path)

        payload = onboard.build_onboarding_json(
            {"name": "Jane Dev", "target_roles": "Backend Engineer",
             "locations": "US Remote, Dallas, TX", "sites": ["indeed"],
             "citizenship": "Canadian", "requires_sponsorship": "yes",
             "work_auth_regions": "Canada", "eligible_countries": "Canada, United States",
             "work_permit_type": "Needs sponsorship"},
            resume_text="Jane Dev\nSKILLS\nPython, AWS\nEXPERIENCE\nAcme",
        )
        result = onboard.run_generation(work, payload)
        assert result.get("ok") is True
        profile_path = work / "career-ops" / "config" / "profile.yml"
        assert profile_path.exists()
        assert (work / "career-ops" / "cv.md").exists()
        assert (work / "career-ops" / "modes" / "_profile.md").exists()
        assert (work / "config" / "search.yml").exists()

        # Work-authorization answers flow form -> JSON -> generated profile.yml.
        profile = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
        wa = profile["work_authorization"]
        assert wa["citizenship"] == "Canadian"
        assert wa["requires_sponsorship"] is True
        assert wa["legally_authorized_to_work_in"] == ["Canada"]
        assert wa["eligible_countries"] == ["Canada", "United States"]
        assert wa["work_permit_type"] == "Needs sponsorship"

    @pytest.mark.parametrize("ticked", [True, False])
    def test_the_career_ops_map_box_round_trips(self, tmp_path, ticked):
        work = _node_workdir(tmp_path)
        form = {"name": "Jane", "target_roles": "Patient Access Rep", "locations": "Dallas, TX",
                "career_ops_map": ticked}
        onboard.run_generation(work, onboard.build_onboarding_json(form, resume_text="Jane\nx"))
        path = work / "config" / "search.yml"
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert config["career_ops_map"]["enabled"] is ticked
        assert onboard.derive_from_search(config)["career_ops_map"] is ticked

        # A page opened before the box existed says nothing about it, so a Save
        # from one leaves the setting, and a hand-set limit beside it, alone.
        config["career_ops_map"]["per_company"] = 2
        path.write_text(yaml.safe_dump(config), encoding="utf-8")
        del form["career_ops_map"]
        onboard.run_generation(work, onboard.build_onboarding_json(form, resume_text="Jane\nx"))
        assert yaml.safe_load(path.read_text(encoding="utf-8"))["career_ops_map"] == {
            "enabled": ticked, "per_company": 2}

    def test_derive_form_reads_back_what_the_generator_wrote(self, tmp_path):
        """The drift guard for derive_form.

        derive_form is a hand-written INVERSE of setup-profile.mjs's YAML
        authorship, and nothing else ties the two together — `generateProfile`
        renaming `candidate.portfolio_url` would leave the whole suite green
        while prefill silently returned nothing for that field. Which is
        invisible: "the box is empty" is the #145 symptom, not an error.

        A unit fixture can't catch that (it would be a third hand-written copy
        of the same shape). Running the REAL generator and reading its output
        back can. Asserted over the keys the input actually set — Node fills
        defaults the form left blank, and those are not drift.
        """
        work = _node_workdir(tmp_path)

        form = {
            "name": "Jane Dev", "email": "jane@example.com", "phone": "+1 (555) 123-4567",
            "location": "Dallas, TX", "linkedin": "linkedin.com/in/janedev",
            "github": "github.com/janedev", "website": "janedev.dev",
            "street": "1 Main St", "state": "TX", "postal_code": "75201",
            "tailoring_instructions": "Lead with impact.",
            "headline": "Hands-on backend engineer", "exit_story": "Moving to platform work.",
            "target_roles": "Backend Engineer, Platform Engineer",
            "negative_roles": "Intern, Director",
            "comp_target": "$150K-190K", "comp_min": "$130K",
            "location_flexibility": "Remote preferred",
            "citizenship": "Canadian", "requires_sponsorship": "yes",
            "work_auth_regions": "Canada", "eligible_countries": "Canada, United States",
            "work_permit_type": "Needs sponsorship",
            "locations": "US Remote, Dallas, TX", "sites": ["indeed"],
            "hours_old": "48", "results_wanted": "75", "distance": "25",
            "include_easy_apply": True,
        }
        onboard.run_generation(work, onboard.build_onboarding_json(form, "Jane Dev\nSKILLS\nPython"))

        derived = onboard.derive_form(work, work / "career-ops")
        for key, sent in form.items():
            assert key in derived, f"{key} was written but derive_form doesn't read it back"
            assert derived[key] == sent, f"{key} did not survive the round trip"

    def test_tailoring_guidance_gets_its_own_file_not_a_profile_yml_key(self, tmp_path, monkeypatch):
        """The guidance used to ride inside profile.yml — pasted into every
        evaluation prompt, where it does nothing — while the tailor the
        work-order uses never read it. The generator writes it to
        career-ops/config/tailoring.md now, and an evaluation of the generated
        copy never sees it."""
        from pipeline._batch_common import eval_system_prompt
        work = _node_workdir(tmp_path)
        form = {"name": "Jane Dev", "tailoring_instructions": "TAILOR_XYZ lead with impact."}
        onboard.run_generation(work, onboard.build_onboarding_json(form, "Jane Dev\nSKILLS\nPython"))
        co = work / "career-ops"
        assert (co / "config" / "tailoring.md").read_text(encoding="utf-8") == "TAILOR_XYZ lead with impact.\n"
        profile = yaml.safe_load((co / "config" / "profile.yml").read_text(encoding="utf-8"))
        assert "tailoring" not in profile
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(tmp_path / "no-handoff"))
        assert "TAILOR_XYZ" not in eval_system_prompt(co)

    def test_blank_guidance_removes_the_file_and_an_absent_field_keeps_it(self, tmp_path):
        work = _node_workdir(tmp_path)
        guidance = work / "career-ops" / "config" / "tailoring.md"
        guidance.write_text("Stale guidance.", encoding="utf-8")
        # A caller that never asked about tailoring leaves the file alone...
        payload = onboard.build_onboarding_json({"name": "Jane"}, "Jane\nSKILLS\nx")
        del payload["info"]["tailoringInstructions"]
        onboard.run_generation(work, payload)
        assert guidance.read_text(encoding="utf-8") == "Stale guidance."
        # ...while the wizard, which always sends the field, clears it.
        onboard.run_generation(work, onboard.build_onboarding_json(
            {"name": "Jane", "tailoring_instructions": "  "}, "Jane\nSKILLS\nx"))
        assert not guidance.exists()

    def test_a_run_not_told_the_guidance_carries_an_older_copys_key_across(self, tmp_path):
        """The interview never asks, and the profile.yml it writes no longer has
        the key — so an older copy's guidance moves to the file rather than
        vanishing with the rewrite."""
        work = _node_workdir(tmp_path)
        co = work / "career-ops"
        (co / "config" / "profile.yml").write_text(
            "tailoring:\n  instructions: Keep it to one page.\n", encoding="utf-8")
        payload = onboard.build_onboarding_json({"name": "Jane"}, "Jane\nSKILLS\nx")
        del payload["info"]["tailoringInstructions"]
        onboard.run_generation(work, payload)
        assert (co / "config" / "tailoring.md").read_text(encoding="utf-8") == "Keep it to one page.\n"
        assert "tailoring" not in yaml.safe_load((co / "config" / "profile.yml").read_text(encoding="utf-8"))

    def test_a_markdown_resume_seeds_cv_md_as_written(self, tmp_path):
        """cv.md is a Markdown CV already: rebuilding one from section-matched
        plain text drops what the matcher does not know (here a Volunteering
        section and every bullet's bold)."""
        work = _node_workdir(tmp_path)
        md = ("# Jane Dev\n\njane@example.com\n\n## Experience\n- **Cut** waits 32%\n\n"
              "## Volunteering\n- Food bank, 2019–2024\n")
        payload = onboard.build_onboarding_json({"name": "Jane Dev"}, "Jane Dev\nExperience\nCut waits 32%",
                                                resume_markdown=md)
        onboard.run_generation(work, payload)
        assert (work / "career-ops" / "cv.md").read_text(encoding="utf-8") == md

    def test_generated_profile_has_no_self_id_section(self, tmp_path):
        """The real generator writes no self-ID section, whatever it is sent
        (#227) — a stale tab's form fields AND the camelCase keys an older
        build_onboarding_json put in `info`, so the generator holds on its own
        rather than only because the mapping stopped passing them."""
        work = _node_workdir(tmp_path)
        payload = onboard.build_onboarding_json(
            {"name": "Jane Dev", **RETIRED_FORM_VALUES}, "Jane Dev\nSKILLS\nPython")
        payload["info"].update(
            eeoGender="Female", eeoRace="Asian", eeoVeteran="I am a protected veteran",
            eeoDisability="Yes, I have a disability",
            eeoConsent=True, eeoSaveAnswers=True, eeoShareAnswers=True)
        assert onboard.run_generation(work, payload).get("ok") is True
        text = (work / "career-ops" / "config" / "profile.yml").read_text(encoding="utf-8")
        assert "voluntary_disclosures" not in yaml.safe_load(text)
        for leak in ("voluntary_disclosures", *RETIRED_ANSWERS, "save_answers", "share_answers"):
            assert leak not in text, leak


class TestCiRunsTheGenerator:
    """The tests marked needs_npm_packages are what ties derive_form and the
    title splitting to the real generator, and CI skipped them all (#236)."""

    @pytest.mark.parametrize("value, skips", [(None, True), ("1", False)])
    def test_the_switch_stops_a_missing_package_from_skipping(self, monkeypatch, value, skips):
        monkeypatch.setitem(globals(), "_node_deps_available", lambda: False)
        monkeypatch.delenv(REQUIRE_NPM_ENV, raising=False)
        if value:
            monkeypatch.setenv(REQUIRE_NPM_ENV, value)
        assert _skip_generator_tests() is skips

    def test_tests_yml_installs_the_packages_and_sets_the_switch(self):
        from tests.test_workflow_artifacts import _steps
        steps = _steps("tests.yml", "test")
        runs = [str(s.get("run") or "") for s in steps]
        pytest_at = next(i for i, run in enumerate(runs) if run.startswith("pytest"))
        assert "npm ci --ignore-scripts" in runs[:pytest_at], runs
        assert (steps[pytest_at].get("env") or {}).get(REQUIRE_NPM_ENV) == "1"


@needs_npm_packages
class TestGroupedRoles:
    """Both real wizard-configured copies typed their target roles as
    slash-grouped alternatives, and the wizard passed each string through
    verbatim as one board query and one `target_titles` entry no title could
    ever contain — the +5 title bonus had never fired on either (#160).
    Driven through the real generator, like the round trip above."""

    FORM = {"name": "Jane", "locations": "Dallas, TX", "sites": ["indeed"]}

    def _generate(self, tmp_path, target_roles, **extra):
        """The search.yml the real generator writes for these target roles."""
        work = _node_workdir(tmp_path)
        form = {**self.FORM, "target_roles": target_roles, **extra}
        result = onboard.run_generation(work, onboard.build_onboarding_json(form, "Jane\nSKILLS\nx"))
        assert result.get("ok") is True, result
        return yaml.safe_load((work / "config" / "search.yml").read_text(encoding="utf-8"))

    def test_slash_and_or_groups_become_separate_queries(self, tmp_path):
        cfg = self._generate(tmp_path, "Patient Access / Patient Registration Representative, "
                                       "research assistant / policy or program analyst")
        terms = cfg["searches"][0]["search_terms"]
        assert terms == ["patient access", "patient registration representative",
                         "research assistant", "policy analyst", "program analyst"]

    def test_title_fragments_are_what_a_title_keeps(self, tmp_path):
        from pipeline import filter as filter_mod
        cfg = self._generate(tmp_path, "Patient Access Representative / Patient Registration Representative")
        titles = cfg["filter"]["target_titles"]
        # The writer never emits what the reader warns about — the filter's own
        # rule, not a re-spelling of it.
        assert filter_mod._warn_unmatchable_titles(titles) == []
        # The stem without the generic suffix: "Patient Access Rep II" earns the bonus.
        assert {"patient access representative", "patient access",
                "patient registration representative", "patient registration"} <= set(titles)

    def test_the_bonus_actually_fires_on_a_real_title(self, tmp_path):
        from pipeline import filter as filter_mod
        cfg = self._generate(tmp_path, "Patient Access / Patient Registration Representative")
        row = {"title": "Patient Access Rep II", "description": ""}
        score, matched = filter_mod.score_job(row, {}, cfg["filter"]["target_titles"], [])
        assert score == filter_mod.SCORE_TITLE_MATCH and matched == ["title:patient access"]

    def test_compound_slash_and_coordinator_are_one_title(self, tmp_path):
        cfg = self._generate(tmp_path, "UI/UX Designer, Patient Care Coordinator")
        assert cfg["searches"][0]["search_terms"] == ["ui/ux designer", "patient care coordinator"]

    def test_negative_roles_split_the_same_way(self, tmp_path):
        cfg = self._generate(tmp_path, "Nurse", negative_roles="Intern, Manager / Director")
        assert cfg["filter"]["negative_titles"] == ["Intern", "Manager", "Director"]

    @pytest.mark.parametrize("before", ["the example", "their own"])
    def test_blank_roles_to_avoid_means_none(self, tmp_path, before):
        """setup.sh copies the example to search.yml first, and its "senior" and
        "manager" stayed on for someone who left the box blank, dropping the very
        jobs they asked for. Emptying the box later changed nothing either."""
        work = _node_workdir(tmp_path)
        search = work / "config" / "search.yml"
        if before == "the example":
            shutil.copy(work / "config" / "search.example.yml", search)
        else:
            search.write_text("filter: {negative_titles: [intern], min_score: 7}\n", encoding="utf-8")
        assert yaml.safe_load(search.read_text(encoding="utf-8"))["filter"]["negative_titles"]

        form = {**self.FORM, "target_roles": "Practice Manager, Senior Nurse", "negative_roles": ""}
        onboard.run_generation(work, onboard.build_onboarding_json(form, "Jane\nSKILLS\nx"))

        cfg = yaml.safe_load(search.read_text(encoding="utf-8"))
        assert cfg["filter"]["negative_titles"] == []
        assert cfg["filter"]["min_score"], "the rest of the filter is left alone"
        assert onboard.derive_from_search(cfg)["negative_roles"] == ""

    @pytest.mark.parametrize("flags, kept", [((), []), (("--auto",), ["senior", "manager"])])
    def test_the_terminal_route_too(self, tmp_path, flags, kept):
        """Enter at every question of the real interview. It called this one optional
        and wrote Junior, Intern and Manager. --auto never asks, so it leaves the
        list as it was."""
        work = _node_workdir(tmp_path)
        search = work / "config" / "search.yml"
        shutil.copy(work / "config" / "search.example.yml", search)
        resume = work / "resume.md"
        resume.write_text("# Jane Doe\njane@example.com\n\n## Skills\nScheduling\n", encoding="utf-8")
        with subprocess.Popen(["node", str(onboard._SCRIPT), "--resume", str(resume), *flags], cwd=work,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as node:
            stop = threading.Timer(60, node.kill)
            stop.start()
            said = b""
            while chunk := node.stdout.read1(4096):
                said += chunk
                if said.endswith(("→ ".encode(), b": ")):
                    node.stdin.write(b"\n")
                    node.stdin.flush()
            stop.cancel()
        assert node.returncode == 0, said.decode("utf-8", "replace")
        assert (b"Roles to avoid" in said) == (not flags)
        assert yaml.safe_load(search.read_text(encoding="utf-8"))["filter"]["negative_titles"] == kept

    def test_the_form_reads_back_what_was_typed(self, tmp_path):
        # profile.yml keeps the user's own text (archetypes), so the wizard shows
        # "Patient Access / Patient Registration Representative", not the split.
        typed = "Patient Access / Patient Registration Representative"
        self._generate(tmp_path, typed)
        assert onboard.derive_form(tmp_path, tmp_path / "career-ops")["target_roles"] == typed


class TestExtractResumeText:
    """onboard.extract_resume_text(bytes, filename) dispatches by the uploaded
    filename's suffix so the UI accepts DOCX/ODT as well as PDF."""

    def test_extracts_docx_bytes(self, tmp_path):
        from docx import Document
        d = Document()
        d.add_paragraph("Jane Dev")
        d.add_paragraph("Python, AWS")
        f = tmp_path / "src.docx"
        d.save(str(f))
        text = onboard.extract_resume_text(f.read_bytes(), "Jane_Resume.docx")
        assert "Jane Dev" in text and "Python, AWS" in text

    def test_unsupported_format_raises(self):
        with pytest.raises(ValueError):
            onboard.extract_resume_text(b"x", "resume.rtf")


@needs_npm_packages
class TestNarrativeDefaults:
    """The Narrative step is optional, and what filled its blanks was an
    engineer's prose — written into profile.yml and _profile.md for every
    candidate, shipped to the cloud, and read by the evaluator as the seed
    whenever no PROFILE.md exists (#161). Blanks now derive from the résumé's
    summary and the first target role. Driven through the real generator."""

    ENGINEERING = ("software", "ship", "full-stack", "technical excellence",
                   "excels in this domain", "impactful products")

    def _generate(self, tmp_path, form, resume):
        work = _node_workdir(tmp_path)
        result = onboard.run_generation(work, onboard.build_onboarding_json(form, resume))
        assert result.get("ok") is True, result
        profile = yaml.safe_load((work / "career-ops" / "config" / "profile.yml").read_text(encoding="utf-8"))
        md = (work / "career-ops" / "modes" / "_profile.md").read_text(encoding="utf-8")
        return work, profile["narrative"], md

    FORM = {"name": "Pat Lee", "locations": "Dallas, TX", "sites": ["indeed"],
            "target_roles": "Patient Access Representative"}
    RESUME = ("Pat Lee\nPROFESSIONAL SUMMARY\nPatient-focused registration professional with "
              "5 years in hospital front-desk operations. Fluent in Epic and insurance verification.\n"
              "SKILLS\nEpic, Scheduling\nEXPERIENCE\nMercy Hospital")

    def test_blank_narrative_derives_from_the_resume_summary(self, tmp_path):
        work, narrative, md = self._generate(tmp_path, self.FORM, self.RESUME)
        summary = "Patient-focused registration professional with 5 years in hospital front-desk operations."
        assert narrative["exit_story"] == summary
        assert narrative["headline"] == summary
        # Recorded as derived, so the wizard shows them blank rather than as
        # answers that would survive a résumé change.
        assert narrative["derived"] == ["headline", "exit_story"]
        derived = onboard.derive_form(work, work / "career-ops")
        assert "headline" not in derived and "exit_story" not in derived
        assert narrative["superpowers"] == []
        block = " ".join(str(v) for v in narrative.values()).lower()
        assert not any(w in block for w in self.ENGINEERING)
        assert summary in md and not any(w in md.lower() for w in self.ENGINEERING)

    def test_blank_narrative_and_no_summary_falls_back_to_the_target_role(self, tmp_path):
        _, narrative, _ = self._generate(tmp_path, self.FORM, "Pat Lee\nSKILLS\nEpic\nEXPERIENCE\nMercy")
        assert narrative["exit_story"] == "Seeking Patient Access Representative roles that build on my experience."
        assert narrative["headline"] == "Patient Access Representative candidate"

    def test_an_abbreviation_does_not_end_the_derived_sentence(self, tmp_path):
        # "Sr." / "yrs." are openings, not sentences; the headline was "Sr.".
        resume = ("Pat Lee\nPROFESSIONAL SUMMARY\nSr. Registrar with 8 yrs. of hospital "
                  "front-desk work. Fluent in Epic.\nSKILLS\nEpic\nEXPERIENCE\nMercy")
        _, narrative, _ = self._generate(tmp_path, self.FORM, resume)
        assert narrative["headline"] == "Sr. Registrar with 8 yrs. of hospital front-desk work."
        assert narrative["exit_story"] == narrative["headline"]

    def test_a_numbered_summary_contributes_its_first_item(self, tmp_path):
        resume = ("Pat Lee\nPROFESSIONAL SUMMARY\n1. Patient-focused registrar with 5 years "
                  "at Mercy.\n2. Epic superuser.\nSKILLS\nEpic\nEXPERIENCE\nMercy")
        _, narrative, _ = self._generate(tmp_path, self.FORM, resume)
        assert narrative["headline"] == "Patient-focused registrar with 5 years at Mercy."

    def test_blank_target_roles_do_not_make_the_candidate_an_engineer(self, tmp_path):
        """The wizard does not require target roles, and the generator defaults
        them to a job family so the search config has a term. That default is
        not the candidate's role, so the narrative must not read it."""
        form = {k: v for k, v in self.FORM.items() if k != "target_roles"}
        _, narrative, _ = self._generate(tmp_path, form, "Pat Lee\nSKILLS\nEpic\nEXPERIENCE\nMercy")
        assert narrative["headline"] == "Candidate"
        assert narrative["exit_story"] == "Seeking roles that build on my experience."

    def test_a_filled_narrative_reaches_profile_yml_and_profile_md(self, tmp_path):
        form = {**self.FORM, "headline": "Front-desk lead who keeps registration moving",
                "exit_story": "Moving into patient access where my Epic scheduling work carries the most weight."}
        work, narrative, md = self._generate(tmp_path, form, self.RESUME)
        assert narrative["headline"] == form["headline"]
        assert narrative["exit_story"] == form["exit_story"]
        assert narrative["derived"] == []
        assert form["exit_story"] in md
        derived = onboard.derive_form(work, work / "career-ops")
        assert derived["headline"] == form["headline"] and derived["exit_story"] == form["exit_story"]

    def test_engineering_rows_still_fire_for_engineering_roles(self, tmp_path):
        # The keyed archetype prose is not removed — it just only applies when a
        # target role names it.
        _, _, md = self._generate(tmp_path, {**self.FORM, "target_roles": "Backend Engineer"},
                                  "Sam\nSKILLS\nGo")
        assert "Backend Engineer" in md and "APIs, databases" in md

    # What the generator writes only for an engineering role, from each of its
    # three tables and the level, for the keys that are ordinary words elsewhere.
    ENGINEERING_TEXT = ("Technical Lead", "System design", "through technical leadership",
                        "Mobile/Cross-Platform", "Modern mobile tooling", "React Native",
                        "Backend Engineer", "Scalable APIs", "Principal/Staff Engineer",
                        "staff/principal", "senior/staff")

    @pytest.mark.parametrize("roles", [
        ("Community Outreach Lead", "Mobile Phlebotomist", "Staff Assistant"),
        # An engineering word is not enough by itself: these are other trades.
        ("Lead Business Developer", "Mobile Maintenance Engineer", "Backend Billing Specialist"),
        ("Assistant Principal", "Leadership Trainer", "Staff Developer"),
    ])
    def test_a_role_outside_engineering_gets_no_engineering_text(self, tmp_path, monkeypatch, roles):
        """"Lead", "Mobile" and "Staff" are ordinary words, and the generator read
        them as engineering wherever they stood in a title (#212). Followed to
        the evaluation prompt, by both ways it gets there: the seed files, and
        the PROFILE.md setup seeds from them."""
        from pipeline._batch_common import eval_system_prompt
        from pipeline.handoff import bootstrap_handoff_dir
        work, _, md = self._generate(tmp_path, {**self.FORM, "target_roles": ", ".join(roles)}, self.RESUME)
        co = work / "career-ops"
        handoff = tmp_path / "handoff"
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(handoff))
        seeds = eval_system_prompt(co)
        bootstrap_handoff_dir(handoff, career_ops=co)
        master = eval_system_prompt(co)
        assert "User Customizations (_profile.md)" in seeds and "the living master" in master
        for prompt in (seeds, master):
            assert roles[0] in prompt
            assert [t for t in self.ENGINEERING_TEXT if t in prompt] == []

        profile = yaml.safe_load((co / "config" / "profile.yml").read_text(encoding="utf-8"))
        assert not any("level" in a for a in profile["target_roles"]["archetypes"])
        for role in roles:
            assert f"| **{role}** | The strengths your résumé shows for this work |" in md
            assert f"| {role} | Your unique strengths and experience |" in md
            assert f'- **For {role} roles:** "I bring a proven track record to {role} work."' in md

    def test_only_the_engineering_role_in_a_mixed_list_reads_as_engineering(self, tmp_path):
        # "Staff" in the assistant's title says nothing about the engineer's level.
        work, _, md = self._generate(
            tmp_path, {**self.FORM, "target_roles": "Staff Assistant, Lead Software Engineer"}, self.RESUME)
        profile = yaml.safe_load((work / "career-ops" / "config" / "profile.yml").read_text(encoding="utf-8"))
        assert [a.get("level") for a in profile["target_roles"]["archetypes"]] == [None, "staff/principal"]
        assert "| **Staff Assistant** |" in md and "| **Technical Lead** |" in md

    def test_the_ways_an_engineering_title_is_written(self, tmp_path):
        roles = {"Senior Full-Stack Engineer": "Full-Stack Engineer",
                 "Mobile App Developer": "Mobile/Cross-Platform Engineer",
                 "Mobile Application Developer": "Mobile/Cross-Platform Engineer",
                 "Backend Go Developer": "Backend Engineer",
                 "Frontend Engineering Manager": "Frontend Engineer",
                 "DevOps Lead": "Cloud/DevOps Engineer",
                 "Lead Engineer": "Technical Lead", "Engineering Lead": "Technical Lead",
                 "Principal Software Engineer": "Principal/Staff Engineer",
                 # "Lead" only as a word: this one keeps its own name.
                 "Leadership Tools Software Engineer": "Leadership Tools Software Engineer"}
        _, _, md = self._generate(tmp_path, {**self.FORM, "target_roles": ", ".join(roles)}, self.RESUME)
        rows = md.split("## Your Target Roles")[1].split("## ")[0]
        assert re.findall(r"^\| \*\*(.+?)\*\* \|", rows, re.M) == list(roles.values())


class TestRunGenerationErrors:
    def test_node_missing_raises_clear_error(self, tmp_path, mocker):
        mocker.patch("pipeline.app.onboard.subprocess.run", side_effect=FileNotFoundError())
        with pytest.raises(onboard.OnboardError, match="node not found"):
            onboard.run_generation(tmp_path, {"info": {}})

    def test_nonzero_exit_surfaces_stderr(self, tmp_path, mocker):
        cp = subprocess.CompletedProcess(args=["node"], returncode=1, stdout="", stderr="kaboom")
        mocker.patch("pipeline.app.onboard.subprocess.run", return_value=cp)
        with pytest.raises(onboard.OnboardError, match="kaboom"):
            onboard.run_generation(tmp_path, {"info": {}})


class TestRunGenerationEnv:
    def test_node_gets_no_credentials(self, tmp_path, mocker, monkeypatch):
        """setup-profile.mjs --from-json calls no provider and no gh; on a
        hosted board it runs for the person's request beside the board's own
        GitHub token, so it is started on node_env like every node child."""
        for name, value in {"GH_TOKEN": "gho_x", "GITHUB_TOKEN": "ghs_x",
                            "GEMINI_API_KEY": "g", "ANTHROPIC_API_KEY": "a",
                            "UI_PASSWORD": "pw", "RESUME_PATH": "resumes/resume.md"}.items():
            monkeypatch.setenv(name, value)
        cp = subprocess.CompletedProcess(args=["node"], returncode=0, stdout='{"ok": true}\n',
                                         stderr="")
        run = mocker.patch("pipeline.app.onboard.subprocess.run", return_value=cp)
        onboard.run_generation(tmp_path, {"info": {}})
        env = run.call_args.kwargs["env"]
        assert not {"GH_TOKEN", "GITHUB_TOKEN", "UI_PASSWORD"} & set(env)
        assert not any(n.endswith("_API_KEY") for n in env)
        # What the generator does read stays.
        assert env["RESUME_PATH"] == "resumes/resume.md" and "PATH" in env
        # Its result line can quote the résumé, in node's UTF-8 whatever the locale.
        assert run.call_args.kwargs["encoding"] == "utf-8"


class TestCloudSetupAtRisk:
    """What a Save would replace in the copy's cloud setup with what the
    wizard generates from the form alone: a required secret the repo has,
    whose source this machine lacks."""

    ALL = list(onboard.REQUIRED_SECRETS)

    @pytest.fixture
    def root(self, tmp_path, monkeypatch):
        monkeypatch.delenv("RESUME_PATH", raising=False)
        return tmp_path

    @staticmethod
    def _secrets(at_risk):
        return [item["secret"] for item in at_risk]

    def test_nothing_on_the_repo_is_nothing_at_risk(self, root):
        assert onboard.cloud_setup_at_risk(root, []) == []

    def test_every_source_missing(self, root):
        assert onboard.cloud_setup_at_risk(root, self.ALL + ["GEMINI_API_KEY"]) == [
            {"secret": s, "what": onboard.SETUP_WORDS[s]} for s in onboard.REQUIRED_SECRETS]

    def test_a_source_on_disk_is_safe(self, root):
        for rel in ("career-ops/cv.md", "career-ops/config/profile.yml", "config/search.yml"):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("x", encoding="utf-8")
        assert self._secrets(onboard.cloud_setup_at_risk(root, self.ALL)) == ["RESUME_TXT_B64"]

    def test_the_resume_is_an_upload_or_one_on_file(self, root):
        assert onboard.cloud_setup_at_risk(root, ["RESUME_TXT_B64"], uploading_resume=True) == []
        (root / "resumes").mkdir()
        (root / "resumes" / "resume.docx").write_bytes(b"PK")
        assert onboard.cloud_setup_at_risk(root, ["RESUME_TXT_B64"]) == []

    def test_the_example_search_config_is_not_the_persons(self, root):
        (root / "config").mkdir()
        (root / onboard.SEARCH_EXAMPLE).write_text("searches: []\n", encoding="utf-8")
        (root / "config" / "search.yml").write_text("searches: []\n", encoding="utf-8")
        assert self._secrets(onboard.cloud_setup_at_risk(root, ["SEARCH_CONFIG_B64"])) == [
            "SEARCH_CONFIG_B64"]
        (root / "config" / "search.yml").write_text("searches: [x]\n", encoding="utf-8")
        assert onboard.cloud_setup_at_risk(root, ["SEARCH_CONFIG_B64"]) == []

    def test_the_words_cover_the_required_secrets(self):
        assert list(onboard.SETUP_WORDS) == onboard.REQUIRED_SECRETS
        assert (Path(onboard._SCRIPT).parent / onboard.SEARCH_EXAMPLE).is_file()


class TestSidecar:
    """The sidecar lets the wizard prefill every field on a revisit so the user
    only touches the knob they want to change. api_key must never land in it —
    the sidecar lives on disk; the key belongs in GitHub Secrets only."""

    def test_load_returns_none_when_missing(self, tmp_path):
        assert onboard.load_sidecar(tmp_path) is None

    def test_save_then_load_round_trips(self, tmp_path):
        payload = {"name": "Jane", "results_wanted": 5, "sites": ["indeed", "linkedin"]}
        onboard.save_sidecar(tmp_path, payload)
        assert onboard.load_sidecar(tmp_path) == payload

    def test_save_strips_api_key(self, tmp_path):
        onboard.save_sidecar(tmp_path, {"name": "Jane", "api_key": "secret-xyz"})
        loaded = onboard.load_sidecar(tmp_path)
        assert "api_key" not in loaded
        # Belt-and-braces: the raw file shouldn't contain the key either.
        raw = (tmp_path / ".ui-cache" / "onboarding.json").read_text(encoding="utf-8")
        assert "secret-xyz" not in raw

    def test_save_strips_every_credential_field(self, tmp_path):
        """The webhook URL is a bearer credential — whoever holds it can post
        into the channel — and the SMTP password is a password. Both go to
        GitHub Secrets; neither may sit in a plain-text sidecar. The address,
        host, port and user are configuration and DO come back, so a revisit
        doesn't make the user retype the whole block."""
        onboard.save_sidecar(tmp_path, {
            "name": "Jane",
            "api_key": "secret-xyz",
            "digest_discord_webhook": "https://discord.com/api/webhooks/1/tok-abc",
            "digest_smtp_pass": "app-pass-def",
            "digest_email_to": "jane@example.com",
            "digest_smtp_host": "smtp.example.com",
            "digest_smtp_port": "587",
            "digest_smtp_user": "jane@example.com",
        })
        loaded = onboard.load_sidecar(tmp_path)
        for field in onboard.SECRET_FORM_FIELDS:
            assert field not in loaded, field
        assert loaded["digest_email_to"] == "jane@example.com"
        assert loaded["digest_smtp_host"] == "smtp.example.com"
        assert loaded["digest_smtp_port"] == "587"
        assert loaded["digest_smtp_user"] == "jane@example.com"
        raw = (tmp_path / ".ui-cache" / "onboarding.json").read_text(encoding="utf-8")
        assert "tok-abc" not in raw and "app-pass-def" not in raw and "secret-xyz" not in raw

    def test_load_returns_none_on_corrupt_file(self, tmp_path):
        # If someone hand-edits the sidecar into invalid JSON, fall back to
        # "no prefill" rather than crash the wizard.
        sidecar = tmp_path / ".ui-cache" / "onboarding.json"
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text("{ not valid json", encoding="utf-8")
        assert onboard.load_sidecar(tmp_path) is None

    def test_save_swallows_io_errors(self, tmp_path, mocker):
        # Sidecar persistence is a UX nicety. If we can't write (read-only fs,
        # antivirus lock, whatever), don't fail the onboarding submission —
        # the secrets have already been written at that point.
        mocker.patch("pipeline.app.onboard.Path.write_text",
                     side_effect=OSError("read-only"))
        # No exception:
        onboard.save_sidecar(tmp_path, {"name": "Jane"})


class TestConfiguredState:
    """`is_configured` answers "has this copy been set up", which the wizard used
    to ask as "is there a sidecar" — i.e. "did someone submit THIS WIZARD" —
    leaving every other setup route looking first-time forever (#145)."""

    def test_bare_checkout_is_not_configured(self, tmp_path):
        assert onboard.is_configured(tmp_path, tmp_path / "career-ops") is False

    def test_search_yml_alone_is_not_evidence(self, tmp_path):
        # setup.sh copies search.example.yml here before the user has answered
        # anything, so its existence says only that setup ran.
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "search.yml").write_text("searches: []", encoding="utf-8")
        assert onboard.is_configured(tmp_path, tmp_path / "career-ops") is False

    @pytest.mark.parametrize("rel", ["config/profile.yml", "cv.md"])
    def test_cli_generated_artifacts_count(self, tmp_path, rel):
        co = tmp_path / "career-ops"
        target = co / rel
        target.parent.mkdir(parents=True)
        target.write_text("x", encoding="utf-8")
        assert onboard.is_configured(tmp_path, co) is True

    def test_sidecar_still_counts(self, tmp_path):
        onboard.save_sidecar(tmp_path, {"name": "Jane"})
        assert onboard.is_configured(tmp_path, tmp_path / "career-ops") is True


class TestResumeOnFile:
    """The step-0 gate asks the disk, in the order onboard_submit falls back
    through — so the gate and the submit behind it can't disagree."""

    def test_absent_when_nothing_on_disk(self, tmp_path):
        assert onboard.resume_on_file(tmp_path) is False

    def test_probes_the_import_formats(self, tmp_path):
        (tmp_path / "resumes").mkdir()
        (tmp_path / "resumes" / "resume.docx").write_bytes(b"x")
        assert onboard.resume_on_file(tmp_path) is True

    def test_honours_resume_path(self, tmp_path, monkeypatch):
        # .env.example documents RESUME_PATH and extract_resume_text() honours
        # it, so a resume under any other name is present as far as the pipeline
        # is concerned. Matching the fixed names alone read it as absent.
        odd = tmp_path / "docs" / "my-cv-2026.docx"
        odd.parent.mkdir(parents=True)
        odd.write_bytes(b"x")
        monkeypatch.setenv("RESUME_PATH", "docs/my-cv-2026.docx")
        assert onboard.resume_on_file(tmp_path) is True

    def test_txt_sidecar_counts(self, tmp_path, monkeypatch):
        # What a previous submit left; onboard_submit reuses it verbatim.
        monkeypatch.delenv("RESUME_PATH", raising=False)
        (tmp_path / "resumes").mkdir()
        (tmp_path / "resumes" / "resume.txt").write_text("Jane Dev", encoding="utf-8")
        assert onboard.resume_on_file(tmp_path) is True


PROFILE_YML = """
candidate:
  full_name: Jane Dev
  email: jane@example.com
  phone: ""
  location: Dallas, TX
  linkedin: linkedin.com/in/janedev
  github: ""
  portfolio_url: janedev.dev
target_roles:
  primary:
    - Senior Backend Engineer
    - Platform Engineer
  archetypes:
    - {name: Senior Backend Engineer, level: senior, fit: primary}
    - {name: Platform Engineer, level: senior, fit: secondary}
    - {name: Staff Engineer, level: senior, fit: secondary}
compensation:
  target_range: $150K-190K
  minimum: $130K
  location_flexibility: Remote preferred
location:
  street: 1 Main St
  state: TX
  postal_code: "75201"
tailoring:
  instructions: Lead with impact.
work_authorization:
  citizenship: US
  legally_authorized_to_work_in: [United States, Canada]
  requires_sponsorship: false
  work_permit_type: Citizen
  eligible_countries: [United States]
# Written by setup before #227 and not yet scrubbed: derive_form must ignore it.
voluntary_disclosures:
  gender: ""
  race_ethnicity: Asian
  veteran_status: ""
  disability_status: ""
  data_processing_consent: true
  save_answers: false
  share_answers: false
narrative:
  headline: Hands-on backend engineer
  exit_story: Moving to platform work.
"""


@pytest.fixture
def profile():
    """PROFILE_YML parsed — a fresh dict per test, since some mutate it."""
    return yaml.safe_load(PROFILE_YML)


@pytest.fixture
def search():
    """SEARCH_YML parsed — fresh per test, as above."""
    return yaml.safe_load(SEARCH_YML)


class TestDeriveFromProfile:
    """Prefill reads the files a RUN uses, so a copy configured any way at all
    shows what is currently in effect before the wizard overwrites it."""

    @pytest.fixture
    def derived(self, profile):
        return onboard.derive_from_profile(profile)

    def test_derived_narrative_fields_are_not_answers(self, profile):
        profile["narrative"]["derived"] = ["headline"]
        out = onboard.derive_from_profile(profile)
        assert "headline" not in out and out["exit_story"] == "Moving to platform work."

    def test_maps_contact_and_address_fields(self, derived):
        assert derived["name"] == "Jane Dev"
        assert derived["email"] == "jane@example.com"
        assert derived["location"] == "Dallas, TX"
        assert derived["linkedin"] == "linkedin.com/in/janedev"
        assert derived["website"] == "janedev.dev"
        assert derived["street"] == "1 Main St"
        assert derived["postal_code"] == "75201"
        # Not from profile.yml any more: the guidance has its own file, read
        # back by derive_form (TestTailoringGuidanceReadBack).
        assert "tailoring_instructions" not in derived

    def test_blank_file_values_are_omitted(self, derived):
        # A blank in the file is a field the setup route never filled, not an
        # answer. Emitting "" would win the merge below and render as an empty
        # box — the exact symptom this exists to fix.
        assert "phone" not in derived
        assert "github" not in derived

    def test_target_roles_come_from_archetypes_not_primary(self, derived):
        # `primary` is the same list truncated to two, so reading it would drop
        # roles 3+ on the next save.
        assert derived["target_roles"] == "Senior Backend Engineer, Platform Engineer, Staff Engineer"

    def test_falls_back_to_primary_without_archetypes(self, profile):
        del profile["target_roles"]["archetypes"]
        assert onboard.derive_from_profile(profile)["target_roles"] == (
            "Senior Backend Engineer, Platform Engineer")

    def test_lists_render_as_the_csv_the_form_uses(self, derived):
        assert derived["work_auth_regions"] == "United States, Canada"
        assert derived["eligible_countries"] == "United States"

    def test_booleans_keep_both_answers(self, derived):
        # Keyed on the key being present, not the value being non-blank: `false`
        # is an answer, and it serializes the way the form's select does.
        assert derived["requires_sponsorship"] == "no"

    def test_self_id_section_is_not_read_back(self, profile):
        """A profile.yml written before #227 still carries the section until it
        is scrubbed, and reading it back would put the answers into the form —
        and into the sidecar the next Save writes. None of the seven comes back,
        however fully the section is filled in."""
        profile["voluntary_disclosures"] = {
            "gender": "Female", "race_ethnicity": "Asian",
            "veteran_status": "I am a protected veteran",
            "disability_status": "Yes, I have a disability",
            "data_processing_consent": True, "save_answers": True, "share_answers": True,
        }
        derived = onboard.derive_from_profile(profile)
        for key in RETIRED_FORM_VALUES:
            assert key not in derived, key
        assert not {"Female", "Asian"} & set(derived.values())

    def test_missing_booleans_are_omitted(self):
        assert "requires_sponsorship" not in onboard.derive_from_profile({})

    @pytest.mark.parametrize("written,expected", [
        (False, "no"), ("false", "no"), ("no", "no"), ("No", "no"),
        (True, "yes"), ("true", "yes"), ("yes", "yes"),
    ])
    def test_quoted_yes_no_is_not_read_as_truthiness(self, written, expected):
        # YAML leaves `requires_sponsorship: "false"` a truthy Python string, so
        # plain truthiness would prefill "yes" — and the next Save would write
        # that inversion back into profile.yml. Hand-edited copies are exactly
        # the population this feature is for.
        derived = onboard.derive_from_profile(
            {"work_authorization": {"requires_sponsorship": written}})
        assert derived["requires_sponsorship"] == expected

    def test_unreadable_boolean_falls_through_to_the_sidecar(self):
        # "maybe" is not an answer; guessing either way would be worse than
        # letting the last submitted value stand.
        derived = onboard.derive_from_profile(
            {"work_authorization": {"requires_sponsorship": "maybe"}})
        assert "requires_sponsorship" not in derived

    def test_garbage_shapes_do_not_raise(self):
        # A half-written profile.yml must degrade to "nothing to prefill".
        assert onboard.derive_from_profile({"candidate": "not a mapping"}) == {}
        assert onboard.derive_from_profile({}) == {}


SEARCH_YML = """
searches:
  - name: US Remote
    sites: [indeed, linkedin]
    results_wanted: 100
    location: United States
    country_indeed: USA
    is_remote: true
  - name: Dallas, TX
    sites: [linkedin]
    results_wanted: 100
    location: Dallas, TX
    country_indeed: USA
    hours_old: 24
    distance: 25
  - name: easy apply
    sites: [indeed]
    results_wanted: 100
    location: Dallas, TX
    country_indeed: USA
    easy_apply: "true"
filter:
  negative_titles: [intern, director]
"""


class TestDeriveFromSearch:
    @pytest.fixture
    def derived(self, search):
        return onboard.derive_from_search(search)

    def test_locations_round_trip_through_the_form(self, derived):
        # The wizard's `locations` field is re-read by parse_locations and
        # rebuilt by build_onboarding_json, so what we derive has to survive
        # that trip and land on the same passes.
        assert derived["locations"] == "US Remote, Dallas, TX"
        entries = onboard.build_onboarding_json(
            {**derived, "distance": derived["distance"]}, "text",
        )["searchSettings"]["locations"]
        assert entries[0] == {"raw": "US Remote", "isRemote": True,
                              "country": "USA", "location": "United States"}
        assert entries[1] == {"raw": "Dallas, TX", "isRemote": False,
                              "country": "USA", "location": "Dallas, TX",
                              "distance": 25}

    def test_pass_name_is_preferred_when_it_still_describes_the_pass(self, derived):
        # setup-profile.mjs writes `name: loc.raw` — the text the user typed. A
        # wizard user who typed "US Remote" must not have it rewritten to the
        # equivalent "Remote United States"; the banner promises the fields show
        # what's in effect, not a restatement of it.
        assert derived["locations"].startswith("US Remote")

    def test_stale_pass_name_loses_to_what_the_pass_searches(self):
        # A hand-edited config whose name no longer matches: the name is a label
        # ("recent local" in the shipped example), not a location, so rebuilding
        # from the fields is the only honest answer.
        derived = onboard.derive_from_search({"searches": [
            {"name": "recent local", "location": "Dallas, TX", "hours_old": 24}]})
        assert derived["locations"] == "Dallas, TX"

    def test_remote_prefix_survives_a_comma_bearing_location(self):
        # "Remote (Dallas, TX)" would split — parse_locations rejoins "City, ST"
        # pairs and "TX)" is not a state code — so the prefix spelling is the
        # one that holds when there's no usable name to fall back on.
        derived = onboard.derive_from_search(
            {"searches": [{"location": "Dallas, TX", "is_remote": True}]})
        assert onboard.parse_locations(derived["locations"]) == ["Remote Dallas, TX"]

    def test_easy_apply_pass_is_a_flag_not_a_location(self, derived):
        assert derived["include_easy_apply"] is True
        assert "easy apply" not in derived["locations"]

    def test_easy_apply_false_when_no_such_pass(self):
        derived = onboard.derive_from_search(
            {"searches": [{"location": "Dallas, TX", "hours_old": 24}]})
        assert derived["include_easy_apply"] is False

    def test_easy_apply_read_the_way_jobspy_reads_it(self):
        # normalize_pass first: `easy_apply: false` sends no filter, so it is
        # not an easy-apply pass however present the key is.
        derived = onboard.derive_from_search(
            {"searches": [{"location": "Dallas, TX", "easy_apply": False}]})
        assert derived["include_easy_apply"] is False

    def test_numbers_and_boards_and_negative_titles(self, derived):
        assert derived["results_wanted"] == "100"
        assert derived["hours_old"] == "24"
        assert derived["distance"] == "25"
        assert derived["sites"] == ["indeed", "linkedin"]
        assert derived["negative_roles"] == "intern, director"

    def test_missing_sites_inherits_the_supported_boards(self):
        # resolve_sites' rule, not a second reading of it: an omitted `sites`
        # scrapes every supported board.
        derived = onboard.derive_from_search({"searches": [{"location": "Dallas, TX"}]})
        assert derived["sites"] == list(SUPPORTED_SITES)

    def test_legacy_single_search_mapping(self):
        derived = onboard.derive_from_search(
            {"search": {"location": "Dallas, TX", "results_wanted": 40}})
        assert derived["locations"] == "Dallas, TX"
        assert derived["results_wanted"] == "40"

    def test_no_passes_yields_no_search_fields(self):
        derived = onboard.derive_from_search({"filter": {"negative_titles": ["intern"]}})
        assert derived == {"negative_roles": "intern"}

    def test_nothing_to_avoid_is_an_answer_and_a_missing_key_is_not(self):
        # An older answer in the sidecar shows only where the file has none.
        assert onboard.derive_from_search({"filter": {"negative_titles": []}}) == {"negative_roles": ""}
        assert onboard.derive_from_search({"filter": {}}) == {}


class TestSearchDetailAtRisk:
    """Saving rewrites `searches:` wholesale from six form fields. That cost
    nothing while only wizard-written configs reached the wizard; hand-written
    ones now do, so what a Save would take away has to be said out loud."""

    def _cfg(self, tmp_path, text):
        p = tmp_path / "search.yml"
        p.write_text(text, encoding="utf-8")
        return p

    def test_silent_for_a_wizard_written_config(self, tmp_path):
        # The warning has to be precise or it is wallpaper: every field here is
        # one the wizard writes and reads back.
        assert onboard.search_detail_at_risk(self._cfg(tmp_path, SEARCH_YML)) == []

    def test_silent_for_the_shipped_example(self, tmp_path):
        example = Path(__file__).resolve().parent.parent / "config" / "search.example.yml"
        assert onboard.search_detail_at_risk(example) == []

    def test_names_pass_keys_the_wizard_cannot_express(self, tmp_path):
        risk = onboard.search_detail_at_risk(self._cfg(tmp_path, """
searches:
  - name: Dallas
    location: "Dallas, TX"
    hours_old: 24
    job_type: fulltime
    linkedin_company_ids: [1441]
    offset: 25
"""))
        assert "job_type" in risk and "linkedin_company_ids" in risk and "offset" in risk

    def test_names_a_location_the_locations_field_would_split(self, tmp_path):
        # parse_locations rejoins only "City, ST" pairs, so this one pass comes
        # back as two ("Berlin" and "Germany"), each re-targeted to the USA.
        risk = onboard.search_detail_at_risk(self._cfg(tmp_path, """
searches:
  - {name: Berlin, location: "Berlin, Germany", country_indeed: Germany, hours_old: 24}
"""))
        assert any("Berlin, Germany" in r for r in risk)

    def test_names_a_country_the_wizard_would_re_infer_differently(self, tmp_path):
        risk = onboard.search_detail_at_risk(self._cfg(tmp_path, """
searches:
  - {name: Springfield, location: Springfield, country_indeed: Canada, hours_old: 24}
"""))
        assert any("country_indeed" in r for r in risk)

    def test_missing_config_is_not_a_warning(self, tmp_path):
        assert onboard.search_detail_at_risk(tmp_path / "nope.yml") == []

    def test_a_filter_key_is_not_at_risk(self, tmp_path):
        # Save rewrites `searches:` wholesale; setup-profile.mjs preserves every
        # `filter:` key but the two title lists, so the remote-consistency
        # guard's switch survives a Save and must not be warned about.
        assert onboard.search_detail_at_risk(self._cfg(tmp_path, """
searches:
  - {name: Dallas, location: "Dallas, TX", hours_old: 24}
filter:
  remote_requires_mention: false
""")) == []


class TestTailoringGuidanceReadBack:
    """The wizard's tailoring box reads back what the tailors follow: the
    guidance file, else an older copy's profile.yml key."""

    def _write(self, tmp_path, guidance=None):
        co = tmp_path / "career-ops"
        (co / "config").mkdir(parents=True)
        (co / "config" / "profile.yml").write_text(PROFILE_YML, encoding="utf-8")
        if guidance is not None:
            (co / "config" / "tailoring.md").write_text(guidance, encoding="utf-8")
        return co

    def test_reads_the_guidance_file(self, tmp_path):
        co = self._write(tmp_path, guidance="# Prefs\n- Lead with outcomes.\n")
        assert onboard.derive_form(tmp_path, co)["tailoring_instructions"] == (
            "# Prefs\n- Lead with outcomes.")

    def test_an_older_copy_reads_its_profile_yml_key(self, tmp_path):
        """So the next Save carries it into the file instead of dropping it."""
        assert onboard.derive_form(tmp_path, self._write(tmp_path))["tailoring_instructions"] == (
            "Lead with impact.")

    @pytest.mark.parametrize("guidance", ["  \n", None])     # emptied, or deleted by hand
    def test_what_the_tailors_follow_outranks_the_last_saves_text(self, tmp_path, guidance):
        """The tailors follow nothing here, so the box must show nothing: the
        sidecar's older text would otherwise fill it and the next Save would
        write it back."""
        co = self._write(tmp_path, guidance=guidance)
        (co / "config" / "profile.yml").write_text("candidate:\n  full_name: Jane\n", encoding="utf-8")
        onboard.save_sidecar(tmp_path, {"tailoring_instructions": "Lead with outcomes."})
        assert onboard.prefill_form(tmp_path, co)["tailoring_instructions"] == ""

    def test_an_unreadable_file_is_neither_shown_blank_nor_deleted(self, tmp_path):
        """Read as blank, the box would be empty and Save would remove the file."""
        co = self._write(tmp_path)
        (co / "config" / "tailoring.md").write_bytes("Use \u201csmart\u201d quotes".encode("cp1252"))
        onboard.save_sidecar(tmp_path, {"tailoring_instructions": "Lead with outcomes."})
        assert onboard.prefill_form(tmp_path, co)["tailoring_instructions"] == "Lead with outcomes."
        kept = onboard.build_onboarding_json({}, "x", keep_guidance_file=True)["info"]
        assert "tailoringInstructions" not in kept            # the generator leaves the file alone
        typed = onboard.build_onboarding_json({"tailoring_instructions": "New."}, "x",
                                              keep_guidance_file=True)["info"]
        assert typed["tailoringInstructions"] == "New."       # something typed is still an answer

    def test_the_field_is_a_real_form_field(self, html):
        assert 'name="tailoring_instructions"' in html


class TestBuildOnboardingJsonMarkdown:
    def test_markdown_rides_beside_the_text_only_when_given(self):
        base = onboard.build_onboarding_json({"name": "Jane"}, "Jane")
        assert "resumeMarkdown" not in base
        md = onboard.build_onboarding_json({"name": "Jane"}, "Jane", resume_markdown="# Jane\n")
        assert md["resumeMarkdown"] == "# Jane\n" and md["resumeText"] == "Jane"

    def test_the_guidance_field_is_always_sent(self):
        """Blank is an answer the wizard gives (the box is always on screen), and
        the generator removes the file for it."""
        assert onboard.build_onboarding_json({}, "x")["info"]["tailoringInstructions"] == ""


class TestImportGuidanceText:
    def test_short_text_comes_back_whole(self):
        out = onboard.import_guidance_text(b"# Prefs\r\n- Lead with outcomes.\r\n", "g.md")
        assert out == {"text": "# Prefs\n- Lead with outcomes.", "truncated": False,
                       "chars": 29, "limit": onboard.GUIDANCE_IMPORT_MAX_CHARS}

    def test_long_text_is_cut_at_a_word_and_says_so(self):
        words = ("emphasise outcomes " * 1000).encode()
        out = onboard.import_guidance_text(words, "g.txt")
        assert out["truncated"] is True and out["chars"] > onboard.GUIDANCE_IMPORT_MAX_CHARS
        assert len(out["text"]) <= onboard.GUIDANCE_IMPORT_MAX_CHARS
        assert out["text"].split()[-1] in ("emphasise", "outcomes")   # never mid-word


class TestMarkdownResume:
    """What cv.md is seeded from: the résumé as written, only for Markdown."""

    def test_markdown_as_written_and_nothing_else(self, tmp_path):
        md = tmp_path / "resume.md"
        md.write_bytes("\ufeff# Jane\n- **Go**\n".encode("utf-8"))
        assert onboard.markdown_resume(md) == "# Jane\n- **Go**\n"
        (tmp_path / "resume.pdf").write_bytes(b"%PDF")
        assert onboard.markdown_resume(tmp_path / "resume.pdf") == ""
        assert onboard.markdown_resume(tmp_path / "missing.md") == ""

    def test_undecodable_markdown_is_said_and_read_as_none(self, tmp_path, capsys):
        md = tmp_path / "resume.md"
        md.write_bytes("# Jos\xe9".encode("cp1252"))
        assert onboard.markdown_resume(md) == ""
        assert "could not re-read resume.md" in capsys.readouterr().out


class TestOnboardHtmlFileFormats:
    """The wizard's two file inputs each mirror a constant in
    pipeline/resume_text.py — the résumé input IMPORT_SUFFIXES, the guidance
    import SUPPORTED_SUFFIXES. A format added there and not here is one the
    server accepts and the file picker hides."""

    @pytest.mark.parametrize("input_id, constant", [
        ("resume", "IMPORT_SUFFIXES"),
        ("tailoring-import", "SUPPORTED_SUFFIXES"),
    ])
    def test_each_input_accepts_exactly_its_formats(self, html, input_id, constant):
        from pipeline import resume_text
        tag = re.search(rf'<input id="{input_id}"[^>]*>', html, re.S).group(0)
        accept = re.search(r'accept="([^"]*)"', tag).group(1)
        accepted = {a.strip() for a in accept.split(",") if a.strip().startswith(".")}
        assert accepted == set(getattr(resume_text, constant))


class TestPrefillMerge:
    """Real files win where they have a home; the sidecar keeps the rest."""

    def _write(self, tmp_path):
        co = tmp_path / "career-ops"
        (co / "config").mkdir(parents=True)
        (co / "config" / "profile.yml").write_text(PROFILE_YML, encoding="utf-8")
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "search.yml").write_text(SEARCH_YML, encoding="utf-8")
        return co

    def test_files_win_over_a_stale_sidecar(self, tmp_path):
        co = self._write(tmp_path)
        onboard.save_sidecar(tmp_path, {"name": "Old Name", "results_wanted": "5"})
        merged = onboard.prefill_form(tmp_path, co)
        assert merged["name"] == "Jane Dev"
        assert merged["results_wanted"] == "100"

    def test_sidecar_supplies_what_the_files_have_no_home_for(self, tmp_path):
        # The Narrative step lands in _profile.md as prose under headings the
        # user is invited to rewrite, so it is read back from the sidecar alone.
        co = self._write(tmp_path)
        onboard.save_sidecar(tmp_path, {"exit_story": "Moving to platform work.",
                                        "deal_breakers": "On-site 5 days"})
        merged = onboard.prefill_form(tmp_path, co)
        assert merged["exit_story"] == "Moving to platform work."
        assert merged["deal_breakers"] == "On-site 5 days"

    def test_cli_configured_copy_prefills_with_no_sidecar_at_all(self, tmp_path):
        merged = onboard.prefill_form(tmp_path, self._write(tmp_path))
        assert merged["name"] == "Jane Dev"
        assert merged["locations"] == "US Remote, Dallas, TX"

    def test_bare_checkout_prefills_nothing(self, tmp_path):
        assert onboard.prefill_form(tmp_path, tmp_path / "career-ops") == {}

    def test_every_derived_key_names_a_real_form_field(self, html, profile, search):
        # prefillForm looks each key up as `[name="<key>"]`, so a derived key
        # that doesn't name a field is prefill that silently does nothing —
        # which is the symptom (blank fields), not an error anyone would see.
        # Guards a rename on either side, over every key the two derivations
        # emit from the fixtures.
        keys = set(onboard.derive_from_profile(profile))
        keys |= set(onboard.derive_from_search(search))
        assert len(keys) > 20, "fixtures should exercise most of the form"
        for key in keys:
            assert re.search(rf'name="{re.escape(key)}"', html), \
                f"derive_form emits {key!r}, which no onboard.html field is named"

    def test_unreadable_yaml_degrades_to_the_sidecar(self, tmp_path):
        co = self._write(tmp_path)
        (co / "config" / "profile.yml").write_text("{ not: [valid", encoding="utf-8")
        onboard.save_sidecar(tmp_path, {"name": "Jane"})
        merged = onboard.prefill_form(tmp_path, co)
        assert merged["name"] == "Jane"
        assert merged["locations"] == "US Remote, Dallas, TX"


class TestArticleDigestSecretWiring:
    """article-digest.md is generated during onboarding (LLM-grounded) and must
    ride along to the cloud as an OPTIONAL secret — present when generation
    succeeded, silently omitted when it didn't (so onboarding never hard-depends
    on the digest)."""

    def _seed_required(self, root):
        (root / "config").mkdir()
        (root / "resumes").mkdir()
        (root / "career-ops" / "config").mkdir(parents=True)
        (root / "career-ops" / "modes").mkdir(parents=True)
        (root / "config" / "search.yml").write_text("searches: []", encoding="utf-8")
        (root / "resumes" / "resume.txt").write_text("resume", encoding="utf-8")
        (root / "career-ops" / "cv.md").write_text("# CV", encoding="utf-8")
        (root / "career-ops" / "config" / "profile.yml").write_text("candidate: {}", encoding="utf-8")

    def test_article_digest_is_an_optional_secret(self):
        assert onboard.SECRET_FILES.get("ARTICLE_DIGEST_B64") == "career-ops/article-digest.md"
        assert "ARTICLE_DIGEST_B64" not in onboard.REQUIRED_SECRETS

    def test_collect_includes_article_digest_when_present(self, tmp_path):
        self._seed_required(tmp_path)
        (tmp_path / "career-ops" / "article-digest.md").write_text("## Proj", encoding="utf-8")
        blobs = onboard.collect_secret_blobs(tmp_path)
        assert "ARTICLE_DIGEST_B64" in blobs
        assert base64.b64decode(blobs["ARTICLE_DIGEST_B64"]).decode() == "## Proj"

    def test_collect_omits_article_digest_when_absent(self, tmp_path):
        self._seed_required(tmp_path)
        blobs = onboard.collect_secret_blobs(tmp_path)
        assert "ARTICLE_DIGEST_B64" not in blobs


class TestProfileMasterSecretWiring:
    """The living PROFILE.md (grown by the browser agent in HANDOFF_OUT_DIR) rides
    to the cloud as an OPTIONAL PROFILE_MASTER_B64 secret, so the cloud evaluator
    scores against the same master as local eval. Special-cased (not in
    SECRET_FILES) because it lives at HANDOFF_OUT_DIR, not a repo-relative path."""

    def _seed_required(self, root):
        (root / "config").mkdir()
        (root / "resumes").mkdir()
        (root / "career-ops" / "config").mkdir(parents=True)
        (root / "config" / "search.yml").write_text("searches: []", encoding="utf-8")
        (root / "resumes" / "resume.txt").write_text("resume", encoding="utf-8")
        (root / "career-ops" / "cv.md").write_text("# CV", encoding="utf-8")
        (root / "career-ops" / "config" / "profile.yml").write_text("candidate: {}", encoding="utf-8")

    def test_profile_master_is_not_required(self):
        assert "PROFILE_MASTER_B64" not in onboard.REQUIRED_SECRETS

    def test_collect_includes_profile_master_when_present(self, tmp_path, monkeypatch):
        self._seed_required(tmp_path)
        handoff_dir = tmp_path / "handoff"
        handoff_dir.mkdir()
        (handoff_dir / "PROFILE.md").write_text("LIVING MASTER PROFILE", encoding="utf-8")
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(handoff_dir))
        monkeypatch.setenv("CAREER_OPS_PATH", str(tmp_path / "career-ops"))   # pin the fallback
        blobs = onboard.collect_secret_blobs(tmp_path)
        assert "PROFILE_MASTER_B64" in blobs
        assert base64.b64decode(blobs["PROFILE_MASTER_B64"]).decode() == "LIVING MASTER PROFILE"

    def test_collect_omits_profile_master_when_absent(self, tmp_path, monkeypatch):
        self._seed_required(tmp_path)
        handoff_dir = tmp_path / "handoff"
        handoff_dir.mkdir()                          # no PROFILE.md anywhere
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(handoff_dir))
        monkeypatch.setenv("CAREER_OPS_PATH", str(tmp_path / "career-ops"))   # fallback dir has none either
        blobs = onboard.collect_secret_blobs(tmp_path)
        assert "PROFILE_MASTER_B64" not in blobs

    def test_collect_does_not_upload_a_blank_seed(self, tmp_path, monkeypatch):
        """The blank PROFILE.md setup seeded before the CV existed went to the
        cloud as PROFILE_MASTER_B64, and the cloud evaluator preferred it to
        the real seed secrets (#283)."""
        from pipeline import handoff
        self._seed_required(tmp_path)
        handoff_dir = tmp_path / "handoff"
        handoff_dir.mkdir()
        (handoff_dir / "PROFILE.md").write_text(handoff.render_profile_md(), encoding="utf-8")
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(handoff_dir))
        monkeypatch.setenv("CAREER_OPS_PATH", str(tmp_path / "career-ops"))
        assert "PROFILE_MASTER_B64" not in onboard.collect_secret_blobs(tmp_path)

    def test_collect_skips_oversized_profile_master(self, tmp_path, monkeypatch, capsys):
        # An append-only PROFILE.md that outgrows GitHub's secret cap must degrade
        # to the seeds (skip + log), not 502 the onboard / strand the provider key.
        self._seed_required(tmp_path)
        handoff_dir = tmp_path / "handoff"
        handoff_dir.mkdir()
        big = "x" * onboard.PROFILE_MASTER_MAX_B64   # base64 ~1.33x → over the cap
        (handoff_dir / "PROFILE.md").write_text(big, encoding="utf-8")
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(handoff_dir))
        monkeypatch.setenv("CAREER_OPS_PATH", str(tmp_path / "career-ops"))
        blobs = onboard.collect_secret_blobs(tmp_path)
        assert "PROFILE_MASTER_B64" not in blobs      # skipped, not a crash
        assert "too large" in capsys.readouterr().out  # and it says why
        assert onboard.profile_master_too_big()        # what the Save asks

    @pytest.mark.parametrize("text", ["LIVING MASTER PROFILE", ""])
    def test_a_profile_that_fits_or_is_missing_is_not_too_big(self, text, tmp_path, monkeypatch):
        (tmp_path / "PROFILE.md").write_text(text, encoding="utf-8")
        monkeypatch.setenv("HANDOFF_OUT_DIR", str(tmp_path))
        monkeypatch.setenv("CAREER_OPS_PATH", str(tmp_path / "career-ops"))
        assert not onboard.profile_master_too_big()


class TestSelfIdStaysOutOfCareerOps:
    """Self-identification answers do not reach career-ops/ at all (#227; see
    _batch_common.scrub_profile_yml_file): not asked for, not mapped, not
    generated, and not kept in the sidecar a later Save could feed back.
    """

    ROOT = Path(__file__).resolve().parent.parent

    def test_generator_never_writes_voluntary_disclosures(self):
        from pipeline._batch_common import _REDACTED_PROFILE_SECTION
        src = (self.ROOT / "setup-profile.mjs").read_text(encoding="utf-8")
        assert _REDACTED_PROFILE_SECTION not in src
        # Neither the interactive interview nor any info.eeo* plumbing is left.
        assert not re.search(r"\beeo[A-Z]", src)

    def test_wizard_collects_no_self_id(self, html):
        assert 'name="eeo_' not in html
        for name in RETIRED_FORM_VALUES:
            assert f'name="{name}"' not in html, name
        js = (self.ROOT / "pipeline" / "app" / "static" / "onboard.js").read_text(encoding="utf-8")
        assert "CONSENT_TOGGLES" not in js

    def test_onboarding_json_carries_no_self_id(self):
        # A browser tab opened before the upgrade still posts these fields.
        payload = onboard.build_onboarding_json(dict(RETIRED_FORM_VALUES), "")
        info = payload["info"]
        assert not [k for k in info if k.lower().startswith("eeo")], sorted(info)
        dumped = json.dumps(payload)
        for value in RETIRED_ANSWERS:
            assert value not in dumped, value

    def test_save_sidecar_drops_retired_fields(self, tmp_path):
        onboard.save_sidecar(tmp_path, {"name": "Jane", **RETIRED_FORM_VALUES})
        raw = (tmp_path / ".ui-cache" / "onboarding.json").read_text(encoding="utf-8")
        assert json.loads(raw) == {"name": "Jane"}

    def test_an_old_sidecar_prefills_none_of_them(self, tmp_path):
        """A sidecar written before #227 holds the answers until the next Save
        rewrites it, and prefill is what hands it to the browser — so they are
        dropped on the read too, not only on save."""
        sidecar = tmp_path / ".ui-cache" / "onboarding.json"
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text(json.dumps({"name": "Jane", **RETIRED_FORM_VALUES}), encoding="utf-8")
        form = onboard.prefill_form(tmp_path, tmp_path / "career-ops")
        assert form.get("name") == "Jane"
        for name in RETIRED_FORM_VALUES:
            assert name not in form, name
        dumped = json.dumps(form)
        for value in RETIRED_ANSWERS:
            assert value not in dumped, value


    OTHER_FIELDS = {
        "name": "Jane Roe", "location_city": "Montréal",
        "sites": ["indeed", "linkedin"], "results_wanted": 75, "include_easy_apply": True,
        "hours_old": None, "exit_story": "Line one.\nLine two \"quoted\".",
    }

    def _old_sidecar(self, tmp_path, payload) -> Path:
        sidecar = tmp_path / ".ui-cache" / "onboarding.json"
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return sidecar

    def test_an_old_sidecar_is_rewritten_without_them(self, tmp_path):
        """Dropping them on the read kept them out of the browser and left them
        on disk until the next Save, which an upgrade does not make anyone do."""
        sidecar = self._old_sidecar(tmp_path, {**self.OTHER_FIELDS, **RETIRED_FORM_VALUES})
        assert onboard.load_sidecar(tmp_path) == self.OTHER_FIELDS
        raw = sidecar.read_text(encoding="utf-8")
        assert json.loads(raw) == self.OTHER_FIELDS         # every other value, as it was
        for name in RETIRED_FORM_VALUES:
            assert name not in raw, name
        for value in RETIRED_ANSWERS:
            assert value not in raw, value
        assert [p.name for p in sidecar.parent.iterdir()] == ["onboarding.json"]

    def test_a_clean_sidecar_is_not_rewritten(self, tmp_path):
        """A forward guard: only a sidecar holding a retired field is written."""
        sidecar = self._old_sidecar(tmp_path, self.OTHER_FIELDS)
        stamp = 1_000_000_000 * 10**9
        os.utime(sidecar, ns=(stamp, stamp))
        assert onboard.load_sidecar(tmp_path) == self.OTHER_FIELDS
        assert sidecar.stat().st_mtime_ns == stamp

    def test_a_failed_rewrite_still_loads(self, tmp_path, monkeypatch):
        """The rewrite never raises: prefill must not fail over a sidecar it
        could not rewrite, and that sidecar is left as it was."""
        sidecar = self._old_sidecar(tmp_path, {**self.OTHER_FIELDS, **RETIRED_FORM_VALUES})
        before = sidecar.read_bytes()

        def refuse(*a, **k):
            raise PermissionError("read-only")
        monkeypatch.setattr(onboard, "atomic_write_text", refuse)
        assert onboard.load_sidecar(tmp_path) == self.OTHER_FIELDS
        assert sidecar.read_bytes() == before

    def test_a_save_landing_meanwhile_is_not_overwritten(self, tmp_path, monkeypatch):
        """The rewrite re-reads the bytes first: a Save between the read and the
        rewrite wrote no retired field, and the older text must not replace it."""
        sidecar = self._old_sidecar(tmp_path, {**self.OTHER_FIELDS, **RETIRED_FORM_VALUES})
        real, reads = Path.read_bytes, []

        def read_then_a_save_lands(self):
            data = real(self)
            if self == sidecar and not reads:
                reads.append(self)
                onboard.save_sidecar(tmp_path, {"name": "Saved meanwhile"})
            return data
        monkeypatch.setattr(Path, "read_bytes", read_then_a_save_lands)
        assert onboard.load_sidecar(tmp_path) == self.OTHER_FIELDS
        assert reads == [sidecar]
        assert json.loads(sidecar.read_text(encoding="utf-8")) == {"name": "Saved meanwhile"}

    def test_the_rewrite_keeps_the_files_own_mode(self, tmp_path, monkeypatch):
        """The sidecar holds a person's prefill, so an owner-only one must not
        come back under the umask's 0644. The spy holds the call on every
        platform and under any umask; the mode check alone passes under a 077
        umask with `mode` dropped."""
        sidecar = self._old_sidecar(tmp_path, {**self.OTHER_FIELDS, **RETIRED_FORM_VALUES})
        sidecar.chmod(0o600)
        mode = stat.S_IMODE(sidecar.stat().st_mode)
        calls, real = [], onboard.atomic_write_text

        def spy(path, content, **kwargs):
            calls.append(kwargs)
            return real(path, content, **kwargs)
        monkeypatch.setattr(onboard, "atomic_write_text", spy)
        assert onboard.load_sidecar(tmp_path) == self.OTHER_FIELDS
        assert calls == [{"mode": mode}]
        assert stat.S_IMODE(sidecar.stat().st_mode) == mode
        assert json.loads(sidecar.read_text(encoding="utf-8")) == self.OTHER_FIELDS

    def test_a_symlinked_sidecar_has_its_target_rewritten(self, tmp_path):
        """Replacing the link itself left every answer in the file it pointed
        at, and quietly cut the link (as for profile.yml)."""
        real = tmp_path / "elsewhere" / "onboarding.json"
        real.parent.mkdir()
        real.write_text(json.dumps({**self.OTHER_FIELDS, **RETIRED_FORM_VALUES}), encoding="utf-8")
        link = tmp_path / ".ui-cache" / "onboarding.json"
        link.parent.mkdir()
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("symlinks need a privilege this machine lacks")
        assert onboard.load_sidecar(tmp_path) == self.OTHER_FIELDS
        assert link.is_symlink()
        raw = real.read_text(encoding="utf-8")
        assert json.loads(raw) == self.OTHER_FIELDS
        for value in RETIRED_ANSWERS:
            assert value not in raw, value
        assert [p.name for p in link.parent.iterdir()] == ["onboarding.json"]
        assert [p.name for p in real.parent.iterdir()] == ["onboarding.json"]

class TestPortfolioUrls:
    def test_combines_portfolio_csv_and_github(self):
        urls = onboard.portfolio_urls(
            {"portfolio": "https://a.com, https://b.com", "github": "https://github.com/me"})
        assert urls == ["https://a.com", "https://b.com", "https://github.com/me"]

    def test_accepts_list_and_skips_blank_github(self):
        assert onboard.portfolio_urls({"portfolio": ["https://a.com"], "github": ""}) == ["https://a.com"]

    def test_empty_when_nothing_supplied(self):
        assert onboard.portfolio_urls({}) == []


class TestOnboardHtmlSites:
    """The wizard must only offer the boards that actually produce rows.
    Glassdoor and ZipRecruiter are Cloudflare-403-walled and Google Jobs drops
    connections mid-response (crashing jobspy), so indeed + linkedin are the
    only supported checkboxes."""

    def test_offers_exactly_the_supported_boards(self, html):
        offered = set(re.findall(r'<input\b[^>]*\bname="sites"[^>]*\bvalue="([^"]+)"', html))
        assert offered == set(SUPPORTED_SITES)


class TestOnboardHtmlAgentClis:
    """The wizard's agent-CLI select restates the registry in
    pipeline/agent_cli.py (static markup can't import it). Scoped to that one
    `<select>`: every option is a registry id and every registry id is offered,
    order-agnostic — the surface may later render it from `/api/onboard/providers`
    and keep a static fallback, and either shape must still satisfy this."""

    @staticmethod
    def _cli_options(html):
        """#local-cli-select's options as [(value, text)]. Text included, so a
        test reading the labels can't pass because this stopped matching."""
        m = re.search(r'<select id="local-cli-select">(.*?)</select>', html, re.S)
        assert m, "no #local-cli-select in onboard.html"
        return re.findall(r'<option\b[^>]*\bvalue="([^"]+)"[^>]*>([^<]*)</option>', m.group(1))

    def test_cli_select_options_equal_the_registry(self, html):
        assert {cid for cid, _ in self._cli_options(html)} == set(AGENT_CLIS)

    def test_apply_only_labels_exactly_the_clis_batch_cannot_run(self, html):
        """Picking an apply-only CLI here used to cost a whole scrape before
        `--batch` died at the runner (#187); the label is what tells the person
        first, so it follows the registry's `batch` field, both ways. (onboard.js
        renders the same words from the providers payload's `batch_note`.)"""
        marked = {cid for cid, text in self._cli_options(html) if APPLY_ONLY_LABEL in text}
        assert marked == {c.id for c in AGENT_CLIS.values() if not c.batch}


class TestOnboardHtmlSubmitPolicy:
    """The wizard's submit-policy select restates handoff.SUBMIT_POLICIES. Only
    the three canonical ids — `review`/`easy-apply`/`all` are accepted on READ
    (an .env a user hand-wrote) but never offered, because the id the wizard
    writes is the id the README and the prompts render."""

    def test_policy_select_options_equal_the_policy_ids(self, html):
        m = re.search(r'<select id="local-submit-policy">(.*?)</select>', html, re.S)
        assert m, "no #local-submit-policy in onboard.html"
        offered = set(re.findall(r'<option\b[^>]*\bvalue="([^"]+)"', m.group(1)))
        assert offered == set(SUBMIT_POLICIES)


class TestDigestFormFields:
    """The digest's delivery secrets reach the cloud through wizard fields whose
    names are the secret names lowercased (onboard.DIGEST_FORM_SECRETS), so the
    form, the endpoint's write loop and pipeline/daily_digest.py's reader cannot
    name different things. Two drift risks, one guard each."""

    def test_every_digest_secret_has_a_field_in_the_markup(self, html):
        named = set(re.findall(r'<input\b[^>]*\bname="(digest_[a-z_]+)"', html))
        # EMAIL_FROM is deliberately not asked for: it defaults to the SMTP user,
        # and one more box for a value that is right by default is one more box.
        expected = {f for f in onboard.DIGEST_FORM_SECRETS} - {"digest_email_from"}
        assert expected <= named, sorted(expected - named)

    def test_the_form_names_are_the_secret_names(self):
        assert onboard.DIGEST_FORM_SECRETS == {
            n.lower(): n for n in daily_digest.SECRET_VARS}

    def test_every_credential_field_is_stripped_from_the_sidecar(self):
        """Deny by default: every digest field the wizard forwards to
        gh.set_secret is a credential unless it is explicitly named as
        configuration. The earlier version of this guard asked whether the
        SECRET name read as a credential (WEBHOOK|PASS|TOKEN|KEY|SECRET) — and
        the field this exists to protect is the one the digest grows next, where
        DIGEST_SLACK_URL or DIGEST_TELEGRAM_CHAT_ID matches none of those words
        and would reach the plain-text sidecar with the suite green."""
        credential = set(onboard.DIGEST_FORM_SECRETS) - onboard.SIDECAR_KEEPABLE_DIGEST_FIELDS
        assert credential, "no digest secret is treated as a credential — check the keep-list"
        assert credential <= onboard.SECRET_FORM_FIELDS, sorted(
            credential - onboard.SECRET_FORM_FIELDS)

    def test_the_keepable_list_names_only_real_digest_fields(self):
        """A keep-list entry that no digest field carries would exempt nothing
        today and silently exempt whatever it was renamed from tomorrow; and a
        field on both lists would be a rule arguing with itself."""
        assert onboard.SIDECAR_KEEPABLE_DIGEST_FIELDS <= set(onboard.DIGEST_FORM_SECRETS)
        assert not (onboard.SIDECAR_KEEPABLE_DIGEST_FIELDS & onboard.SECRET_FORM_FIELDS)

    def test_no_stripped_field_is_invented(self):
        """The other direction: a name in SECRET_FORM_FIELDS that no form field
        carries would strip nothing and quietly stop protecting whatever it was
        renamed from."""
        known = set(onboard.DIGEST_FORM_SECRETS) | {"api_key"}
        assert onboard.SECRET_FORM_FIELDS <= known


class TestSupportedSitesMirror:
    """setup-profile.mjs restates SUPPORTED_SITES because Node can't import the
    Python constant. That mirror is what writes search.yml, so drift between the
    two silently reintroduces a dead board into every generated config."""

    def test_mjs_mirror_matches_the_python_constant(self):
        root = Path(__file__).resolve().parent.parent
        src = (root / "setup-profile.mjs").read_text(encoding="utf-8")
        m = re.search(r"const SUPPORTED_SITES = \[([^\]]*)\]", src)
        assert m, "no SUPPORTED_SITES literal found in setup-profile.mjs"
        mirrored = tuple(re.findall(r"'([^']+)'", m.group(1)))
        assert mirrored == SUPPORTED_SITES
