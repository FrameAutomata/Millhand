"""Regression cases for reading an optional candidate profile."""

import pytest

from pipeline.candidate_profile import ApplyProfile


@pytest.fixture
def profile_path(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    return config / "profile.yml"


@pytest.mark.parametrize(
    "contents",
    ["candidate: [", "available_from: 2026-02-30\n", "- first\n", "scalar\n"],
    ids=["invalid-yaml", "invalid-date", "list-root", "scalar-root"],
)
def test_bad_documents_use_empty_defaults(tmp_path, profile_path, contents):
    profile_path.write_text(contents, encoding="utf-8")
    assert ApplyProfile.load(tmp_path) == ApplyProfile()


@pytest.mark.parametrize("candidate", ["[first]", "scalar", "null"])
def test_bad_candidate_section_does_not_hide_location(tmp_path, profile_path, candidate):
    profile_path.write_text(
        f"candidate: {candidate}\nlocation: {{city: Paris, country: FR}}\n",
        encoding="utf-8",
    )
    assert ApplyProfile.load(tmp_path) == ApplyProfile(city="Paris", country="FR")


def test_bad_location_section_does_not_hide_candidate(tmp_path, profile_path):
    profile_path.write_text(
        "candidate: {full_name: ' Example Person ', email: person@example.test, city: Lyon}\n"
        "location: [unknown]\n",
        encoding="utf-8",
    )
    assert ApplyProfile.load(tmp_path) == ApplyProfile(
        full_name="Example Person", email="person@example.test", city="Lyon"
    )


def test_valid_profile_prefers_candidate_city(tmp_path, profile_path):
    profile_path.write_text(
        "candidate: {city: ' Lyon '}\nlocation: {city: Paris, country: FR}\n",
        encoding="utf-8",
    )
    assert ApplyProfile.load(tmp_path) == ApplyProfile(city="Lyon", country="FR")


def test_missing_profile_uses_empty_defaults(tmp_path):
    assert ApplyProfile.load(tmp_path) == ApplyProfile()


@pytest.mark.parametrize("blank", ["", "null", "~", "''"])
def test_a_field_with_no_value_is_blank_not_the_word_none(tmp_path, profile_path, blank):
    """A cover letter's contact line read "Jane Doe, None, Dallas" (#289)."""
    profile_path.write_text(
        f"candidate:\n  full_name: {blank}\n  email: {blank}\n  city: {blank}\n"
        f"location:\n  country: {blank}\n", encoding="utf-8")
    assert ApplyProfile.load(tmp_path) == ApplyProfile()
