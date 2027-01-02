"""Tests for pipeline/screen.py"""

import csv
import json
import os
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

from pipeline import screen as screen_mod
from pipeline.screen import (
    classify_liveness,
    extract_description,
    linkedin_guest_jd_url,
    run,
)

# A Cloudflare interstitial: HTTP 200, short body, no apply control. The shape
# every "unreadable, not gone" case in this file is about.
CLOUDFLARE_WALL = (
    "<html><head><title>Just a moment...</title></head><body>"
    "Enable JavaScript and cookies to continue. Ray ID: 8f2a1b3c9d0e"
    "</body></html>"
)


class TestLinkedInGuestUrl:
    """Test the LinkedIn /jobs/view/ → guest job-posting endpoint mapping.
    The guest endpoint serves the full JD without the login wall that the
    regular page hits from datacenter IPs."""

    GUEST = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4419521927"

    def test_bare_id(self):
        assert linkedin_guest_jd_url(
            "https://www.linkedin.com/jobs/view/4419521927"
        ) == self.GUEST

    def test_trailing_slash(self):
        assert linkedin_guest_jd_url(
            "https://www.linkedin.com/jobs/view/4419521927/"
        ) == self.GUEST

    def test_query_string(self):
        assert linkedin_guest_jd_url(
            "https://www.linkedin.com/jobs/view/4419521927?refId=abc&trk=xyz"
        ) == self.GUEST

    def test_slug_prefix(self):
        # LinkedIn sometimes includes a title slug before the numeric ID.
        assert linkedin_guest_jd_url(
            "https://www.linkedin.com/jobs/view/software-engineer-at-acme-4419521927"
        ) == self.GUEST

    def test_no_www(self):
        assert linkedin_guest_jd_url(
            "https://linkedin.com/jobs/view/4419521927"
        ) == self.GUEST

    def test_non_linkedin_returns_none(self):
        assert linkedin_guest_jd_url("https://indeed.com/viewjob?jk=abc123") is None
        assert linkedin_guest_jd_url("https://www.glassdoor.com/job-listing/12345") is None

    def test_linkedin_non_view_url_returns_none(self):
        # A LinkedIn URL that isn't a job-view URL shouldn't map to a guest JD.
        assert linkedin_guest_jd_url("https://www.linkedin.com/company/acme") is None

    def test_empty_or_none_input(self):
        assert linkedin_guest_jd_url("") is None
        assert linkedin_guest_jd_url(None) is None

    @pytest.mark.parametrize("url", [
        # A job-alert email's link.
        "https://www.linkedin.com/comm/jobs/view/4419521927/?trackingId=abc%3D%3D&refId=x",
        "https://linkedin.com/comm/jobs/view/software-engineer-at-acme-4419521927",
        # The job a search or collection page has open.
        "https://www.linkedin.com/jobs/search/?currentJobId=4419521927&keywords=nurse",
        "https://www.linkedin.com/jobs/collections/recommended/?currentJobId=4419521927",
    ], ids=["alert-email", "alert-email-slug", "search-page", "collection-page"])
    def test_the_other_spellings_of_a_job_a_person_pastes(self, url):
        # Fetched as pasted, each reads LinkedIn's sign-in page.
        assert linkedin_guest_jd_url(url) == self.GUEST

    @pytest.mark.parametrize("url", [
        "https://jobs.example.com/search/?currentJobId=4419521927",
        "https://linkedin.com.example.net/jobs/search/?currentJobId=4419521927",
        "https://notlinkedin.com/comm/jobs/view/4419521927",
        "https://www.linkedin.com/jobs/search/?currentJobId=4419521927x",
        "https://www.linkedin.com/jobs/search/?currentJobId=%D9%A4%D9%A4",  # Arabic-Indic digits
        "https://www.linkedin.com/comm/jobs/view/\u0661\u0662\u0663\u0664",
        "https://www.linkedin.com/jobs/view/\u0661\u0662\u0663\u0664",
        "https://www.linkedin.com/comm/feed/",
        "https://[::1/jobs/search/?currentJobId=1",                         # not a URL at all
    ], ids=["other-site", "lookalike-host", "comm-elsewhere", "not-a-number",
            "not-ascii-digits", "comm-not-ascii-digits", "view-not-ascii-digits",
            "comm-not-a-job", "unparseable"])
    def test_the_other_spellings_count_only_on_linkedin(self, url):
        # An id in another script's digits is no job either: the guest
        # endpoint answers 404 for it, which would read as a closed posting.
        assert linkedin_guest_jd_url(url) is None
        assert not screen_mod.is_liveness_verifiable(url)


class TestIndeedJobKey:
    """Extract the `jk` job key from an Indeed posting URL. The key is what the
    jobData GraphQL liveness check queries by (see TestFetchIndeedExpiry) — the
    page itself is Cloudflare-walled to a plain fetch, so the URL's only role is
    carrying the key. Non-Indeed hosts must never match: a jk-shaped param on
    another site is not an Indeed key."""

    def test_viewjob_url(self):
        assert screen_mod.indeed_job_key(
            "https://www.indeed.com/viewjob?jk=abc123def4567890"
        ) == "abc123def4567890"

    def test_jk_among_other_params(self):
        assert screen_mod.indeed_job_key(
            "https://www.indeed.com/viewjob?from=serp&jk=1a2b3c4d5e6f7a8b&tk=xyz"
        ) == "1a2b3c4d5e6f7a8b"

    def test_mobile_and_country_subdomains(self):
        assert screen_mod.indeed_job_key(
            "https://m.indeed.com/viewjob?jk=abc123def4567890") == "abc123def4567890"
        assert screen_mod.indeed_job_key(
            "https://de.indeed.com/viewjob?jk=abc123def4567890") == "abc123def4567890"

    def test_redirect_style_url_with_jk(self):
        # rc/clk-style tracking URLs still carry the jk param.
        assert screen_mod.indeed_job_key(
            "https://www.indeed.com/rc/clk?jk=abc123def4567890&from=web"
        ) == "abc123def4567890"

    def test_first_top_level_jk_wins_over_nested_jk(self):
        """Regression: a greedy scan used to capture the LAST jk= in the string,
        so an un-encoded jk inside a redirect param's VALUE hijacked the key —
        the wrong key comes back absent from jobData and the LIVE role gets
        discarded. The genuine posting key is the top-level jk param."""
        assert screen_mod.indeed_job_key(
            "https://www.indeed.com/rc/clk?jk=abc123def4567890&url=http://o/a?jk=aaaaaaaaaaaaaaaa"
        ) == "abc123def4567890"
        assert screen_mod.indeed_job_key(
            "https://www.indeed.com/viewjob?jk=abc123def4567890&next=https://x.com/v?jk=bbbbbbbbbbbbbbbb"
        ) == "abc123def4567890"

    def test_jk_only_inside_a_param_value_does_not_count(self):
        # ?url=...?jk=... carries no top-level jk — there is no posting key here.
        assert screen_mod.indeed_job_key(
            "https://www.indeed.com/rc/clk?url=http://o/a?jk=zzzzzzzzzzzzzzzz"
        ) is None

    def test_indeed_url_without_jk(self):
        assert screen_mod.indeed_job_key("https://www.indeed.com/jobs?q=engineer") is None

    def test_non_indeed_host_with_jk_param(self):
        assert screen_mod.indeed_job_key("https://evil.example/viewjob?jk=abc123") is None
        assert screen_mod.indeed_job_key(
            "https://www.linkedin.com/jobs/view/123?jk=abc123") is None

    def test_lookalike_domain(self):
        assert screen_mod.indeed_job_key("https://notindeed.com/viewjob?jk=abc123") is None

    def test_empty_or_none_input(self):
        assert screen_mod.indeed_job_key("") is None
        assert screen_mod.indeed_job_key(None) is None


class TestClassifyLiveness:
    def test_http_404_expired(self):
        result, reason = classify_liveness(404, "https://example.com", "page content")
        assert result == "expired"
        assert "404" in reason

    def test_http_410_expired(self):
        result, reason = classify_liveness(410, "https://example.com", "page content")
        assert result == "expired"
        assert "410" in reason

    def test_error_redirect_url_expired(self):
        result, reason = classify_liveness(200, "https://example.com?error=true", "some content " * 50)
        assert result == "expired"
        assert "error redirect" in reason

    def test_hard_expired_body_no_longer_available(self):
        result, reason = classify_liveness(200, "https://example.com", "This job is no longer available.")
        assert result == "expired"

    def test_hard_expired_position_filled(self):
        result, reason = classify_liveness(200, "https://example.com", "This position has been filled.")
        assert result == "expired"

    def test_hard_expired_job_expired(self):
        result, reason = classify_liveness(200, "https://example.com", "This job has expired.")
        assert result == "expired"

    def test_hard_expired_no_longer_accepting(self):
        result, reason = classify_liveness(200, "https://example.com", "We are no longer accepting applications.")
        assert result == "expired"

    def test_hard_expired_applications_closed(self):
        result, reason = classify_liveness(200, "https://example.com", "Applications are closed.")
        assert result == "expired"

    def test_apply_button_active(self):
        body = "Senior Software Engineer at Acme Corp. " * 20 + "Apply now to join our team."
        result, reason = classify_liveness(200, "https://example.com", body)
        assert result == "active"
        assert "apply" in reason.lower()

    def test_easy_apply_active(self):
        body = "Senior Software Engineer. " * 20 + "Easy Apply"
        result, reason = classify_liveness(200, "https://example.com", body)
        assert result == "active"

    def test_short_body_is_held_not_expired(self):
        """`expired` requires positive evidence that the posting is GONE. A body
        too short to judge is unread, not removed — it is equally an unrecognised
        challenge, a JS shell, or a truncated response, and `expired` would write
        it to scan-history as permanently dead."""
        result, reason = classify_liveness(200, "https://example.com", "Short page")
        assert result == "throttled"
        assert "insufficient content" in reason

    def test_content_without_apply_uncertain(self):
        long_body = "This is a job listing for a software engineer. " * 20
        result, reason = classify_liveness(200, "https://example.com", long_body)
        assert result == "uncertain"
        assert "no apply control" in reason

    def test_listing_page_expired(self):
        body = "Search for jobs page is loaded. " * 20
        result, reason = classify_liveness(200, "https://example.com", body)
        assert result == "expired"
        assert "listing page" in reason

    def test_jobs_found_listing_expired(self):
        body = "125 jobs found matching your search. " * 20
        result, reason = classify_liveness(200, "https://example.com", body)
        assert result == "expired"

    def test_hard_expired_case_insensitive(self):
        result, reason = classify_liveness(200, "https://example.com", "JOB IS NO LONGER AVAILABLE.")
        assert result == "expired"


GUEST_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4419521927"
APPLY_BUTTON = ('<button class="apply-button" data-tracking-control-name='
                '"public_jobs_apply-link-onsite">Apply</button>')
CLOSED_BANNER = ('<figure class="closed-job closed-job__flavor"><figcaption '
                 'class="closed-job__flavor--closed">No longer accepting applications'
                 "</figcaption></figure>")


def linkedin_page(sentence, top_card=APPLY_BUTTON):
    """A LinkedIn guest page: the top card, then the description. The employer's
    sentence follows a nested </div>, as in a description built from divs."""
    return ('<section class="core-rail"><h1 class="top-card-layout__title">Patient Access '
            f'Representative</h1>{top_card}</section><div class="description__text">'
            '<section class="show-more-less-html"><div class="show-more-less-html__markup">'
            f"<div>About us.</div><p>{sentence}</p>"
            + "<p>Greets patients and verifies insurance.</p>" * 12 + "</div></section></div>")


# Sentences a live posting carries. Many are from the live examples in
# career-ops' own liveness tests.
LIVE_SENTENCES = [
    "Applications will be accepted until the position has been filled.",
    "<b>Open until</b> the position has been filled.",
    "This posting will come down once we are no longer accepting applications.",
    "We will contact shortlisted candidates once applications have closed.",
    "If this job is no longer available, search our careers page.",
    "In the event the position has been filled, we will keep your resume on file.",
    "This job is closed when we have enough applicants.",
    "This position is filled by a passionate nurse who loves people.",
    "This role is filled by the person who handles payroll.",
    "This posting is filled by a nurse who reports to other directors.",
    "This role no longer requires a degree.",
    "This position no longer reports to the CTO.",
    "Our clinics are closed on December 25.",
    "Our Series B funding round closed on May 15.",
    "Applications will be closed on December 15.",
    "This job is no longer available to external agencies.",
    "This role is no longer open to candidates outside Canada.",
    "This job is no longer available in your location.",
    "This role is no longer accepting applications via LinkedIn Easy Apply.",
    "We are no longer accepting applications from staffing agencies.",
    "This role is no longer taking applications by email.",
    "Our job seekers are no longer open to discrimination.",
    "Every job here is union. Our night clinic is no longer open.",
    "Applications closed? Join our talent community.",
]

CLOSED_SENTENCES = [
    "This job is no longer available.",
    "This job is<!-- --> no&nbsp;longer available in this role.",
    "This job is no longer available to agencies. This job is no longer available.",
    "Sorry, the position you are looking for has been filled.",
    "This position has been filled by another candidate.",
    "This position is filled by an internal candidate.",
    "This role is filled by the person who accepted our offer.",
    "This position is filled by someone we hired in May.",
    "This position was filled by a nurse from our own team.",
    "This position is now filled by a nurse.",
    "This position is filled.",
    "Applications will be accepted until the position has been filled. This position has been filled.",
    "After careful consideration, the position has been filled.",
    "We are no longer accepting applications for the Registered Nurse position.",
    "This position is no longer accepting new candidates.",
    "This role is no longer open to new applicants.",
    "This role is no longer available at this time.",
    "The job posting for Registered Nurse (Remote) is no longer open.",
    "This job listing is closed as of today.",
    "This job is closed until further notice.",
    "This posting is closed.",
    "We're sorry, the job posting has expired.",
    "This role is no longer being advertised.",
    "This position is no longer vacant.",
    "This job is no longer available on our website.",
    "This job is no longer available to apply for.",
    "This vacancy has been filled.",
    "Applications for this job are now closed.",
    "Posted 27 Oct 2026 Closed on 26 Nov 2026",
    "Closed on 26 Nov 2026",
    "Status: open. Applications for this advertised post closed on December 3.",
    "Job not found",
    "Diese Stelle ist bereits besetzt.",
    "Cette offre n'est plus disponible.",
]


class TestClosureIsThePostingsOwn:
    """A closure is believed when the posting says it, not when its description
    uses the same words: the verdict hides the role for good (`screened-dead`),
    and the re-check Discards an evaluated one on it."""

    @pytest.mark.parametrize("sentence", LIVE_SENTENCES)
    def test_a_linkedin_description_closes_nothing(self, sentence):
        assert classify_liveness(200, GUEST_URL, linkedin_page(sentence))[0] == "active"

    @pytest.mark.parametrize("sentence", ["This job is no longer available.",
                                          "Build a page that shows 3 jobs found."])
    def test_not_even_with_no_apply_control_to_be_seen(self, sentence):
        page = linkedin_page(sentence, top_card="")
        assert classify_liveness(200, GUEST_URL, page)[0] == "uncertain"

    @pytest.mark.parametrize("left_over", ["", '<button data-tracking-control-name='
                                               '"public_jobs_apply-link-offsite">Apply</button>'])
    def test_linkedins_banner_closes_whatever_the_description_says(self, left_over):
        page = linkedin_page("To apply, send a resume.", CLOSED_BANNER + left_over)
        result, reason = classify_liveness(200, GUEST_URL, page)
        assert result == "expired"
        assert reason.startswith("body:")       # what the board's own sentence reads
        reworded = page.replace("No longer accepting applications", "Candidatures closes")
        assert classify_liveness(200, GUEST_URL, reworded)[0] == "expired"

    @pytest.mark.parametrize("banner", [
        CLOSED_BANNER, "<p class='renamed'>No longer accepting applications</p>"])
    def test_a_banner_beside_an_apply_control_closes_nothing(self, banner):
        """LinkedIn drops the control when it closes a job, so both on one page
        is a layout we do not know, and it may be on every live page."""
        closed = linkedin_page("We are hiring.", banner)
        assert classify_liveness(200, GUEST_URL, closed)[0] == "expired"
        both = linkedin_page("We are hiring.", banner + APPLY_BUTTON)
        assert classify_liveness(200, GUEST_URL, both)[0] == "active"

    @pytest.mark.parametrize("sentence", LIVE_SENTENCES)
    def test_a_live_page_elsewhere_stays_live(self, sentence):
        body = f"<html><body><p>{sentence}</p>" + "<p>Great role.</p>" * 40 + "<a>Apply</a></body></html>"
        assert classify_liveness(200, "https://careers.example/job/1", body)[0] == "active"

    @pytest.mark.parametrize("sentence", CLOSED_SENTENCES)
    def test_a_closed_page_elsewhere_is_still_closed(self, sentence):
        body = f"<html><body><p>{sentence}</p>" + "<p>Great role.</p>" * 40 + "<a>Apply</a></body></html>"
        assert classify_liveness(200, "https://careers.example/job/1", body)[0] == "expired"

    def test_wording_nobody_sees_closes_nothing(self):
        body = ('<html><body><script>var text = {closed: "This job is no longer available"}</script>'
                '<div data-closed="No longer accepting applications">Great role.</div><a>Apply</a>'
                "</body></html>")
        assert classify_liveness(200, "https://careers.example/job/1", body)[0] == "active"

    def test_the_reason_quotes_the_page(self):
        assert classify_liveness(200, "https://careers.example/job/1", "<p>Sorry, this job is closed.</p>") \
            == ("expired", "body: this job is closed")


SCREEN_COLS = ["title", "company", "job_url", "relevance_score"]
DESC_COLS = ["title", "company", "job_url", "description", "relevance_score",
             "location", "is_remote", "remote_only"]


def write_filtered_csv(path: Path, cols_or_rows, rows=None) -> None:
    """A filtered_jobs.csv for the run() tests.

    Module-level so every run() test class shares one copy — the column list is
    what the stage screens against, and it had accumulated a copy per class.
    Called as (path, rows) for the default columns, or (path, cols, rows) when a
    test needs the description column too.
    """
    cols, rows = (SCREEN_COLS, cols_or_rows) if rows is None else (cols_or_rows, rows)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=cols)
        writer.writeheader()
        writer.writerows(rows)


def write_screen_config(path: Path, liveness: bool = False, timeout: int = 8) -> None:
    path.write_text(
        f"screen:\n  liveness: {'true' if liveness else 'false'}\n  liveness_timeout: {timeout}\n",
        encoding="utf-8",
    )


class TestRunScreen:
    def test_liveness_disabled_is_noop(self, tmp_path, monkeypatch):
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=False)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, [
            {"title": "Eng", "company": "Acme", "job_url": "https://job.com", "relevance_score": 8},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        result = run(cfg)
        assert result == 0
        with open(filtered, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 1

    def test_missing_csv_returns_zero(self, tmp_path, monkeypatch):
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", tmp_path / "nonexistent.csv")
        result = run(cfg)
        assert result == 0

    def test_records_easy_apply_urls_before_dedup(self, tmp_path, monkeypatch, career_ops_dir):
        # A SmartApply role already in scan-history is dropped by the pre-screen
        # dedup, but its easy_apply flag must still be recorded so the UI can
        # gate its apply button — the recording must happen before the drop.
        from pipeline.bridge import load_easy_apply_urls

        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        (career_ops_dir / "data" / "scan-history.tsv").write_text(
            "url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n"
            "https://www.indeed.com/viewjob?jk=seen\t2026-01-01\tjobspy\teng\tacme\tadded\n",
            encoding="utf-8",
        )
        filtered = tmp_path / "filtered_jobs.csv"
        with open(filtered, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(
                f, fieldnames=["title", "company", "job_url", "relevance_score", "easy_apply"]
            )
            w.writeheader()
            w.writerow({"title": "Eng", "company": "Acme",
                        "job_url": "https://www.indeed.com/viewjob?jk=seen",
                        "relevance_score": 8, "easy_apply": "True"})
            w.writerow({"title": "Dev", "company": "Globex",
                        "job_url": "https://www.indeed.com/viewjob?jk=new",
                        "relevance_score": 7, "easy_apply": "False"})
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        monkeypatch.setattr(screen_mod, "fetch_and_classify",
                            lambda url, timeout=8: ("active", "apply control visible", ""))

        run(cfg, career_ops_dir)

        urls = load_easy_apply_urls(career_ops_dir)
        assert "https://www.indeed.com/viewjob?jk=seen" in urls   # recorded despite dedup
        assert "https://www.indeed.com/viewjob?jk=new" not in urls  # easy_apply False

    def test_drops_expired_keeps_active(self, tmp_path, monkeypatch, mocker):
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, [
            {"title": "Active Job", "company": "Acme", "job_url": "https://active.com", "relevance_score": 8},
            {"title": "Expired Job", "company": "Globex", "job_url": "https://expired.com", "relevance_score": 6},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        def mock_fetch(url, timeout=8):
            if "active" in url:
                return "active", "apply control visible", ""
            return "expired", "HTTP 404", ""

        mocker.patch.object(screen_mod, "fetch_and_classify", side_effect=mock_fetch)
        result = run(cfg)
        assert result == 1
        with open(filtered, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 1
        assert rows[0]["title"] == "Active Job"

    def test_keeps_uncertain_jobs(self, tmp_path, monkeypatch, mocker):
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, [
            {"title": "Uncertain Job", "company": "Initech", "job_url": "https://uncertain.com", "relevance_score": 7},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("uncertain", "content present, no apply control", ""),
        )
        result = run(cfg)
        assert result == 0
        with open(filtered, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 1

    def test_throttled_job_held_not_kept_and_not_recorded_dead(self, tmp_path, monkeypatch, mocker):
        """A rate-limited (throttled) fetch is HELD for the next run, not
        finalized this run: the job is dropped from the output (otherwise it
        reaches evaluation with an empty JD, since a throttle wall isn't
        backfillable) AND it is NOT recorded screened-dead (it's not gone). With
        neither the kept nor the dead path recording its URL, the next scrape
        re-finds and re-checks it — mirroring recheck's 'retry next run'."""
        co = tmp_path / "career-ops"
        (co / "data").mkdir(parents=True)
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, [
            {"title": "Active Job", "company": "Acme", "job_url": "https://active.com", "relevance_score": 8},
            {"title": "Throttled Job", "company": "Globex", "job_url": "https://throttled.com", "relevance_score": 6},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        monkeypatch.setattr(screen_mod.time, "sleep", lambda *_: None)  # skip retry backoff

        def mock_fetch(url, timeout=8):
            if "active" in url:
                return "active", "apply control visible", ""
            return "throttled", "HTTP 403 (rate-limited / sign-in wall)", ""
        mocker.patch.object(screen_mod, "fetch_and_classify", side_effect=mock_fetch)

        run(cfg, career_ops_path=co)

        with open(filtered, newline="", encoding="utf-8") as f:
            titles = {r["title"] for r in csv.DictReader(f)}
        assert titles == {"Active Job"}   # throttled job held back, not kept
        sh = co / "data" / "scan-history.tsv"
        sh_text = sh.read_text(encoding="utf-8") if sh.exists() else ""
        assert "throttled.com" not in sh_text   # not recorded screened-dead


class TestExtractDescription:
    """Test screen.extract_description — site-specific selectors + body fallback."""

    def test_empty_returns_empty(self):
        assert extract_description("") == ""

    def test_linkedin_show_more_less_markup(self):
        html_body = (
            "<html><body>"
            "<div>chrome</div>"
            '<div class="show-more-less-html__markup show-more-less-html__markup--clamp-after-5">'
            "Software Engineer at Acme. Build distributed systems in Go and Python."
            "</div>"
            "<div>footer</div>"
            "</body></html>"
        )
        result = extract_description(html_body)
        assert "Software Engineer at Acme" in result
        assert "Build distributed systems in Go and Python" in result
        # Chrome/footer text from outside the JD container should be excluded.
        assert "chrome" not in result
        assert "footer" not in result

    def test_indeed_job_description_text_container(self):
        html_body = (
            "<html><body>"
            '<div id="jobDescriptionText">Backend Engineer — Spring Boot, PostgreSQL, AWS</div>'
            "</body></html>"
        )
        result = extract_description(html_body)
        assert "Backend Engineer" in result
        assert "PostgreSQL" in result

    def test_glassdoor_jd_content(self):
        html_body = (
            '<div class="jobDescriptionContent some-other-class">'
            "Senior Software Engineer working on developer tools."
            "</div>"
        )
        result = extract_description(html_body)
        assert "Senior Software Engineer" in result

    def test_strips_html_tags_and_decodes_entities(self):
        html_body = (
            '<div class="show-more-less-html__markup">'
            "<p>Work with <strong>Python</strong> &amp; Rust.</p>"
            "<ul><li>5+ years exp</li></ul>"
            "</div>"
        )
        result = extract_description(html_body)
        assert "Python" in result
        assert "Rust" in result
        assert "5+ years exp" in result
        assert "<strong>" not in result
        # Entity was decoded.
        assert "&amp;" not in result
        assert "&" in result

    def test_strips_script_and_style_blocks(self):
        # Scripts/styles in the JD container should not bleed into the description.
        html_body = (
            '<div class="show-more-less-html__markup">'
            "<script>var tracking = true;</script>"
            "<style>.x{color:red}</style>"
            "Actual job description here"
            "</div>"
        )
        result = extract_description(html_body)
        assert "Actual job description here" in result
        assert "tracking" not in result
        assert "color:red" not in result

    def test_body_fallback_when_no_known_selector(self):
        html_body = (
            "<html><head><title>x</title></head>"
            "<body><h1>Random Job Site</h1><p>Generic JD content goes here.</p></body></html>"
        )
        result = extract_description(html_body)
        assert "Random Job Site" in result
        assert "Generic JD content" in result

    def test_truncates_to_max_chars(self):
        long = "x" * 20000
        html_body = f'<div class="show-more-less-html__markup">{long}</div>'
        result = extract_description(html_body)
        assert len(result) <= screen_mod._MAX_DESCRIPTION_CHARS


    def test_an_unclosed_script_keeps_its_text_and_a_later_style_still_goes(self):
        # Nothing closes the <script>, so it is not an element to drop: its
        # tag is stripped and its text kept. The <style> after it is closed,
        # and goes.
        html_body = ('<div class="show-more-less-html__markup">'
                     "<script>var tracking = 1; <style>.x{color:red}</style>"
                     "Care coordinator role</div>")
        assert extract_description(html_body) == "var tracking = 1; Care coordinator role"

    def test_a_container_nothing_closes_is_read_to_the_end_of_the_page(self):
        html_body = ('<html><body>Sign in <div class="show-more-less-html__markup">'
                     "<div>Care coordinator role</div>Nights only.</body></html>")
        assert extract_description(html_body) == "Care coordinator role Nights only."

    @pytest.mark.parametrize("opening", [
        '<div class="show-more-less-html__markup">',
        '<div id="jobDescriptionText">',
        '<div class="jobDescriptionContent">',
    ])
    @pytest.mark.parametrize("inside", [
        "<div>About us</div><div>Required: RN license</div>",
        "<div>About us<div>Required: RN license</div></div>",
        "<DIV\nclass='x'>About us</DIV >Required: RN license",
        "<div title='a <b> c'>About us</div>Required: RN license",
        "<script>el = '<div>'</script>About us<div>Required: RN license</div>",
    ], ids=["side-by-side", "nested", "spelling", "lt-in-attribute", "div-in-script"])
    def test_a_description_built_of_blocks_is_read_whole(self, opening, inside):
        """#326: it ended at the first block's </div>, before what is required."""
        text = extract_description(f"<body><div>nav</div>{opening}{inside}</div><div>footer</div>")
        assert "About us" in text and "Required: RN license" in text
        assert "nav" not in text and "footer" not in text

    def test_an_extra_closing_tag_ends_the_description_as_in_a_browser(self):
        html_body = ('<div id="jobDescriptionText"><div>About us</div></div>'
                     "<div>footer</div></div>")
        assert extract_description(html_body) == "About us"

    def test_another_element_named_like_a_div_is_not_one(self):
        html_body = ('<div id="jobDescriptionText">About <divider></divider>us'
                     "<div-x></div-x> all</div><div>footer</div>")
        assert "footer" not in extract_description(html_body)

    def test_a_container_that_cleans_to_nothing_tries_the_next_site(self):
        html_body = ('<div class="show-more-less-html__markup"><br></div>'
                     '<div id="jobDescriptionText">Care coordinator role</div>')
        assert extract_description(html_body) == "Care coordinator role"


# What the guarded fetch's cap allows, one shape per pattern that used to take
# quadratic time on it — each a few KB gzipped, so well inside every bound the
# fetch puts on the bytes.
_LINEAR_PAGES = {
    "job": "job ",                                    # job[^.!?\n]*no longer open
    "digits": "7",                                    # \d+\s+jobs?\s+found
    "attention-required": "attention required ",      # attention required.*cloudflare
    "body-tags": "<body>",                            # <body[^>]*>(.*?)</body>
    "body-unclosed": "<body",
    "script-tags": "<script>",                        # <(script|style)[^>]*>.*?</\1>
    "lt": "<",                                        # <[^>]+>
    "linkedin-unclosed": '<div class="show-more-less-html__markup">',   # (.*?)</div>
    "linkedin-no-gt": '<div class="show-more-less-html__markup',
    "indeed-unclosed": '<div id="jobDescriptionText">',
    "div-unclosed": "<div",
    "blocks": "<div>a</div>",
    "indeed-nested": '<div id="jobDescriptionText"><div>',
    "indeed-empty": '<div id="jobDescriptionText"></div>',
    "class-unclosed": '<div class="',
    "condition": "until the position has been filled ",
    "limited": "this job is closed to agencies ",     # a match that is not a closure
    "looking-for": "the job you are ",
    "closed-on": "job " + "a " * 25,                  # job ... closed on 26 nov
    "closed-on-dates": "clinics closed on 26 nov ",   # each one looked at, none names the posting
    "description-unclosed": '<div class="description__text',
}

# Run in a child process: a pattern that takes quadratic time holds the GIL for
# the whole search, so in-process the test could neither time it out nor be
# interrupted — it would hold the suite for hours, which is the defect itself.
_LINEAR_CHILD = r"""
import json, sys, time
from pipeline import screen
unit = json.loads(sys.stdin.read())
page = unit * (screen._MAX_PUBLIC_BODY_BYTES // len(unit))
took = {}
started = time.process_time()
screen.classify_liveness(200, "https://jobs.example/j/1", page)
took["classify_liveness"] = time.process_time() - started
started = time.process_time()
screen.classify_liveness(200, "https://www.linkedin.com/jobs/view/1", page)
took["classify_liveness, LinkedIn"] = time.process_time() - started
started = time.process_time()
screen.extract_description(page)
took["extract_description"] = time.process_time() - started
print(json.dumps(took))
"""


class TestLinearInThePage:
    """classify_liveness and extract_description read a page in time linear in
    it. Python's `re` holds the GIL for the whole of one search, so a pattern
    that took quadratic time froze the process — a hosted board's event loop,
    Refresh and Push included — past every deadline the guarded fetch has, and
    its 5 MB cap is what turned seconds into hours: 320 KB of "job " took 36 s
    before the fix, and at the cap it was hours. A linear pass over the cap
    takes under a second on a laptop; the bound leaves a slow runner room and
    is still a thousandth of what a quadratic pass costs there."""

    SECONDS = 5           # CPU time, per call
    TIMEOUT = 120         # wall time for the child, which a regression hits

    @pytest.mark.parametrize("unit", list(_LINEAR_PAGES.values()), ids=list(_LINEAR_PAGES))
    def test_a_page_at_the_cap_is_read_in_linear_time(self, unit):
        root = Path(__file__).resolve().parent.parent
        try:
            done = subprocess.run(
                [sys.executable, "-c", _LINEAR_CHILD], input=json.dumps(unit),
                capture_output=True, text=True, cwd=root, timeout=self.TIMEOUT,
                env={**os.environ, "PYTHONPATH": str(root)})
        except subprocess.TimeoutExpired:
            pytest.fail(f"reading {unit!r} repeated to the cap took over {self.TIMEOUT} s")
        assert done.returncode == 0, done.stderr
        took = json.loads(done.stdout)
        slow = {name: round(seconds, 2) for name, seconds in took.items()
                if seconds > self.SECONDS}
        assert not slow, f"{unit!r} repeated to the cap: {slow}"


class TestLinearPatternsMatchWhatTheyDid:
    """The liveness patterns rewritten to run in linear time match exactly the
    pages their upstream spellings (career-ops' liveness-core.mjs) matched:
    each only stops a scan that could not lead anywhere new."""

    UPSTREAM = {
        r"job[^.!?\n]*no longer open": screen_mod._HARD_EXPIRED,
        r"\d+\s+jobs?\s+found": screen_mod._LISTING_PAGE,
        r"attention required.*cloudflare": screen_mod._BOT_CHALLENGE,
    }
    TOKENS = ["job", "JOB", "jo", "b", " ", "\n", "x", "no longer open", "No Longer Open",
              "no longer", " open", "7", "12", " jobs", " job", " found", "\t",
              "attention required", "Attention Required", "!", " | ", "cloudflare",
              "Cloudflare", "\u0661"]

    @staticmethod
    def _rewritten(upstream: str, patterns):
        # Found by the words it ends on, so a reordered list still finds it.
        (found,) = [p for p in patterns if p.pattern.endswith(upstream[-8:])]
        assert found.pattern != upstream
        return found

    @pytest.mark.parametrize("upstream", list(UPSTREAM))
    def test_the_same_pages_match(self, upstream):
        old = re.compile(upstream, re.I)
        new = self._rewritten(upstream, self.UPSTREAM[upstream])
        rng = random.Random(upstream)
        for _ in range(5000):
            page = "".join(rng.choice(self.TOKENS) for _ in range(rng.randint(0, 24)))
            assert bool(old.search(page)) == bool(new.search(page)), repr(page)


class TestARepeatIsFetchedOnce:
    """A posting bridge leaves out as a repeat was recorded nowhere, so screen
    fetched it again on every run, spending the LinkedIn allowance new postings
    are read with."""

    def test_the_next_run_does_not_fetch_it(self, tmp_path, monkeypatch, mocker):
        from pipeline import bridge
        cfg, filtered = tmp_path / "search.yml", tmp_path / "filtered_jobs.csv"
        write_screen_config(cfg, liveness=True)
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        monkeypatch.setattr(bridge, "FILTERED_PATH", filtered)
        career_ops = tmp_path / "career-ops"
        (career_ops / "data").mkdir(parents=True)
        (career_ops / "data" / "applications.md").write_text(
            "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
            "|---|---|---|---|---|---|---|---|---|\n"
            "| 1 | 2026-08-25 | Acme | Eng | 4/5 | Evaluated | null | [1](reports/1.md) "
            "| https://www.linkedin.com/jobs/view/4100000001/ — APPLY |\n", encoding="utf-8")
        page = '<div class="show-more-less-html__markup">' + "Build things. " * 40 + "</div>"
        fetch = mocker.patch.object(screen_mod, "fetch_and_classify",
                                    return_value=("active", "apply control visible", page))
        for _ in range(2):
            write_filtered_csv(filtered, DESC_COLS, [
                {"title": "Eng", "company": "Acme", "description": "", "relevance_score": 8,
                 "job_url": "https://www.linkedin.com/jobs/view/4100000002/"}])
            run(cfg, career_ops_path=career_ops)
            assert bridge.run(career_ops) == []
        assert fetch.call_count == 1


class TestBackfillDescription:
    """Test that screen.run populates missing description fields from the
    fetched page body — the whole point of skipping linkedin_fetch_description."""

    def test_backfills_empty_description(self, tmp_path, monkeypatch, mocker):
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Eng", "company": "Acme", "job_url": "https://x.com",
             "description": "", "relevance_score": 8},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        page_html = (
            '<html><body>Apply now! '
            '<div class="show-more-less-html__markup">'
            'Backfilled job description content with enough chars to look real. ' * 10
            + '</div></body></html>'
        )
        mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("active", "apply control visible", page_html),
        )

        run(cfg)

        with open(filtered, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 1
        assert "Backfilled job description content" in rows[0]["description"]

    def test_linkedin_job_fetched_via_guest_endpoint(self, tmp_path, monkeypatch, mocker):
        # The whole point of this fix: a LinkedIn job_url should be fetched
        # through the guest job-posting API, not the login-walled /jobs/view/
        # page. job_url in the CSV stays unchanged; only the fetch target swaps.
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        view_url = "https://www.linkedin.com/jobs/view/4419521927"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Eng", "company": "Acme", "job_url": view_url,
             "description": "", "relevance_score": 8},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        guest_html = (
            '<div class="show-more-less-html__markup">'
            'Full LinkedIn JD from the guest endpoint. ' * 10
            + '</div>'
        )
        fetch_spy = mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("active", "content present", guest_html),
        )

        run(cfg)

        # fetch_and_classify must have been called with the guest URL, not the
        # original /jobs/view/ URL.
        called_url = fetch_spy.call_args.args[0]
        assert called_url == (
            "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4419521927"
        )

        # And the description got backfilled from the guest fragment.
        with open(filtered, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert "Full LinkedIn JD from the guest endpoint" in rows[0]["description"]
        # job_url in the CSV is unchanged — user still clicks the human page.
        assert rows[0]["job_url"] == view_url

    def test_non_board_job_fetched_via_original_url(self, tmp_path, monkeypatch, mocker):
        """A URL with no site-specific transport is fetched as-is."""
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        url = "https://careers.acme.com/jobs/123"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Eng", "company": "Acme", "job_url": url,
             "description": "", "relevance_score": 8},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        page = '<div id="jobDescriptionText">Acme JD body here. ' * 20 + '</div>'
        fetch_spy = mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("active", "content present", page),
        )

        run(cfg)

        assert fetch_spy.call_args.args[0] == url

    def test_indeed_job_is_not_page_fetched(self, tmp_path, monkeypatch, mocker):
        """Indeed rows go through the batched jobData API, never the page.

        This replaces a test that asserted the opposite ("non-LinkedIn URLs are
        fetched as-is"). That assertion only ever held against a mock: a real
        unauthenticated GET of an Indeed posting answers 401 with a ~1.6KB
        JavaScript redirect to `?from=bot-detection-anonymous`, which carries no
        JD to extract and trips the anti-bot check — so every Indeed row
        resolved `throttled` and was held, every run, forever. Page-fetching
        Indeed is not a capability being given up here; it stopped working
        upstream, and the dispatcher is what makes the code say so."""
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        indeed_url = "https://www.indeed.com/viewjob?jk=abc123"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Eng", "company": "Acme", "job_url": indeed_url,
             "description": "Indeed ships the JD at scrape time.",
             "relevance_score": 8},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        fetch_spy = mocker.patch.object(screen_mod, "fetch_and_classify")
        expiry_spy = mocker.patch.object(
            screen_mod, "fetch_indeed_expiry", return_value={"abc123": False}
        )

        run(cfg)

        expiry_spy.assert_called_once()
        assert list(expiry_spy.call_args.args[0]) == ["abc123"]
        fetch_spy.assert_not_called()
        with open(filtered, newline="", encoding="utf-8") as f:
            assert len(list(csv.DictReader(f))) == 1, "live Indeed row must survive"

    def test_indeed_live_row_survives_a_walled_page(self, tmp_path, monkeypatch, mocker):
        """The regression, end to end: the jobData API says live, so the row is
        kept — even though a page fetch would have returned the bot-detection
        interstitial that used to hold it."""
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Patient Access Rep", "company": "Acme Health",
             "job_url": "https://www.indeed.com/viewjob?jk=live1",
             "description": "JD from the scrape.", "relevance_score": 9},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        # If anything reaches the page transport, fail loudly rather than
        # silently reproducing the bug under a mock that returns a JD.
        mocker.patch.object(
            screen_mod, "fetch_and_classify",
            side_effect=AssertionError("Indeed must not be page-fetched"),
        )
        mocker.patch.object(
            screen_mod, "fetch_indeed_expiry", return_value={"live1": False}
        )

        dropped = run(cfg)

        assert dropped == 0
        with open(filtered, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert [r["title"] for r in rows] == ["Patient Access Rep"]

    def test_indeed_expired_row_is_dropped(self, tmp_path, monkeypatch, mocker):
        """Routing must not cost the expired verdict: expired=True still drops."""
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Gone", "company": "Acme",
             "job_url": "https://www.indeed.com/viewjob?jk=dead1",
             "description": "JD.", "relevance_score": 9},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        mocker.patch.object(screen_mod, "fetch_and_classify")
        mocker.patch.object(
            screen_mod, "fetch_indeed_expiry", return_value={"dead1": True}
        )

        assert run(cfg) == 1

    def test_preserves_existing_description(self, tmp_path, monkeypatch, mocker):
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        original_desc = "Original Indeed-provided description that should not be overwritten."
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Eng", "company": "Acme", "job_url": "https://x.com",
             "description": original_desc, "relevance_score": 8},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        page_html = (
            '<div class="show-more-less-html__markup">DIFFERENT content from page fetch.</div>'
            + 'Apply now! ' * 50
        )
        mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("active", "apply control visible", page_html),
        )

        run(cfg)

        with open(filtered, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert rows[0]["description"] == original_desc

    def test_no_backfill_when_extract_finds_nothing(self, tmp_path, monkeypatch, mocker):
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Eng", "company": "Acme", "job_url": "https://x.com",
             "description": "", "relevance_score": 8},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        # Body empty → nothing to extract; row should still pass through.
        mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("active", "apply control visible", ""),
        )

        run(cfg)

        with open(filtered, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 1
        assert rows[0]["description"] == ""

    def test_skips_already_seen_urls_before_fetching(self, tmp_path, monkeypatch, mocker):
        """URLs in scan-history.tsv must not trigger an HTTP fetch — that's
        the whole point of pre-screen dedup."""
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Old", "company": "Acme", "job_url": "https://seen.com",
             "description": "", "relevance_score": 8},
            {"title": "New", "company": "Globex", "job_url": "https://new.com",
             "description": "", "relevance_score": 7},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        # Pre-seed scan-history with the "seen" URL.
        career_ops = tmp_path / "career-ops"
        (career_ops / "data").mkdir(parents=True)
        (career_ops / "data" / "scan-history.tsv").write_text(
            "url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n"
            "https://seen.com\t2026-05-01\tjobspy\tOld\tAcme\tadded\n",
            encoding="utf-8",
        )

        # Spy on fetch_and_classify — must only be called for the new URL.
        fetch_spy = mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("active", "apply control visible", ""),
        )

        run(cfg, career_ops_path=career_ops)

        # Exactly one fetch — for the unseen URL.
        assert fetch_spy.call_count == 1
        assert fetch_spy.call_args.args[0] == "https://new.com"

        with open(filtered, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        # Only the unseen URL survives the CSV write-back.
        assert len(rows) == 1
        assert rows[0]["job_url"] == "https://new.com"

    def test_records_dead_urls_to_scan_history(self, tmp_path, monkeypatch, mocker):
        """Expired URLs get appended to scan-history with status `screened-dead`
        so subsequent runs skip them via the same early-dedup path."""
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Dead Role", "company": "Acme", "job_url": "https://dead.com",
             "description": "", "relevance_score": 8},
            {"title": "Live Role", "company": "Globex", "job_url": "https://live.com",
             "description": "", "relevance_score": 7},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        career_ops = tmp_path / "career-ops"
        (career_ops / "data").mkdir(parents=True)

        def mock_fetch(url, timeout=8):
            if "dead" in url:
                return "expired", "HTTP 404", ""
            return "active", "apply control visible", ""

        mocker.patch.object(screen_mod, "fetch_and_classify", side_effect=mock_fetch)

        run(cfg, career_ops_path=career_ops)

        hist = (career_ops / "data" / "scan-history.tsv").read_text(encoding="utf-8")
        # Header + one screened-dead row.
        lines = [ln for ln in hist.splitlines() if ln.strip()]
        assert lines[0].startswith("url\t")
        assert len(lines) == 2
        assert "https://dead.com" in lines[1]
        assert "screened-dead" in lines[1]
        assert "https://live.com" not in hist

    def test_a_linkedin_role_recorded_dead_before_the_fix_comes_back(
            self, tmp_path, monkeypatch, mocker):
        """Its description, not LinkedIn, said it was filled. The search returns
        it again, so it is fetched again, read as live and kept."""
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        url = "https://www.linkedin.com/jobs/view/4419521927"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Rep", "company": "Acme", "job_url": url, "description": "",
             "relevance_score": 8}])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        career_ops = tmp_path / "career-ops"
        (career_ops / "data").mkdir(parents=True)
        hist = career_ops / "data" / "scan-history.tsv"
        before = ("url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n"
                  f"{url}\t2026-12-20\tjobspy\tRep\tAcme\tscreened-dead\n")
        hist.write_text(before, encoding="utf-8")
        page = linkedin_page(LIVE_SENTENCES[0])
        mocker.patch.object(
            screen_mod, "fetch_and_classify",
            side_effect=lambda url, timeout=8: (*classify_liveness(200, url, page), page))

        run(cfg, career_ops_path=career_ops)

        with open(filtered, newline="", encoding="utf-8") as f:
            assert [r["job_url"] for r in csv.DictReader(f)] == [url]
        assert hist.read_text(encoding="utf-8") == before

    def test_dead_url_skipped_on_subsequent_run(self, tmp_path, monkeypatch, mocker):
        """End-to-end: first run records the dead URL; second run skips it
        entirely (no fetch attempted)."""
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        career_ops = tmp_path / "career-ops"
        (career_ops / "data").mkdir(parents=True)

        # Run 1: URL is dead.
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Dead", "company": "Acme", "job_url": "https://gone.com",
             "description": "", "relevance_score": 8},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        fetch_spy = mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("expired", "HTTP 404", ""),
        )
        run(cfg, career_ops_path=career_ops)
        assert fetch_spy.call_count == 1  # fetched once on run 1

        # Run 2: same URL appears again in filtered_jobs.csv. We expect ZERO
        # additional fetches because it's now in scan-history.
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Dead", "company": "Acme", "job_url": "https://gone.com",
             "description": "", "relevance_score": 8},
        ])
        fetch_spy.reset_mock()
        run(cfg, career_ops_path=career_ops)
        assert fetch_spy.call_count == 0

    def test_no_career_ops_path_means_no_dedup_or_recording(self, tmp_path, monkeypatch, mocker):
        """Back-compat: callers that don't pass career_ops_path get the old
        behavior — screen runs everything and records nothing externally."""
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            {"title": "Dead", "company": "Acme", "job_url": "https://dead.com",
             "description": "", "relevance_score": 8},
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        fetch_spy = mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("expired", "HTTP 404", ""),
        )
        # Default call (no career_ops_path) must not raise and must still fetch.
        run(cfg)
        assert fetch_spy.call_count == 1

    def test_adds_description_column_if_missing_from_csv(self, tmp_path, monkeypatch, mocker):
        """A CSV written without a `description` column should still get one
        added so the backfill survives the write-back."""
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        filtered = tmp_path / "filtered_jobs.csv"
        # No description column at all.
        fieldnames = ["title", "company", "job_url", "relevance_score"]
        with open(filtered, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerow({"title": "Eng", "company": "Acme",
                             "job_url": "https://x.com", "relevance_score": 8})
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        page_html = (
            '<div class="show-more-less-html__markup">JD body.</div>' + "Apply " * 100
        )
        mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("active", "apply control visible", page_html),
        )

        run(cfg)

        with open(filtered, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            assert "description" in (reader.fieldnames or [])
            rows = list(reader)
        assert rows[0]["description"] == "JD body."


class TestClassifyThrottle:
    """LinkedIn rate-limits a burst of guest-endpoint fetches with a 403/429/999
    anti-bot sign-in wall. classify_liveness must report that as `throttled`
    (couldn't read it) — NEVER active/expired — so a wall can't be read as live
    or cause a false discard, and the retry/skip layers can react."""

    def test_throttle_statuses_are_throttled(self):
        from pipeline.screen import classify_liveness
        for st in (403, 429, 999):
            # Body even contains apply text — the throttle status must still win.
            res, _ = classify_liveness(st, "https://www.linkedin.com/x", "Easy Apply " * 50)
            assert res == "throttled", (st, res)

    def test_404_410_still_expired(self):
        from pipeline.screen import classify_liveness
        assert classify_liveness(404, "https://x", "")[0] == "expired"
        assert classify_liveness(410, "https://x", "")[0] == "expired"

    def test_closed_body_still_expired(self):
        from pipeline.screen import classify_liveness
        assert classify_liveness(200, "https://x",
                                 "This job is no longer accepting applications.")[0] == "expired"

    def test_live_page_still_active(self):
        from pipeline.screen import classify_liveness
        body = "Senior Software Engineer. " * 30 + "Apply now to join."
        assert classify_liveness(200, "https://x", body)[0] == "active"

    def test_expired_jd_redirect_url_is_expired(self):
        # A closed job's human /jobs/view/ page 302s to a search page tagged
        # expired_jd_redirect — treat that as expired (the non-guest fallback path).
        from pipeline.screen import classify_liveness
        body = "Software engineer jobs " * 50
        res, _ = classify_liveness(
            200, "https://www.linkedin.com/jobs/acme-jobs?trk=expired_jd_redirect", body)
        assert res == "expired"


class TestClassifyEachRetry:
    """A `throttled` fetch is retried with backoff before giving up — a transient
    rate-limit shouldn't leave a role unverified if a retry gets the real page."""

    def test_retries_throttled_then_succeeds(self, monkeypatch):
        seq = iter([("throttled", "HTTP 403", ""), ("expired", "HTTP 404", "")])
        monkeypatch.setattr(screen_mod, "fetch_and_classify", lambda url, timeout=8: next(seq))
        monkeypatch.setattr(screen_mod.time, "sleep", lambda *_: None)
        rows = list(screen_mod.classify_each(["https://x"], lambda u: u, timeout=8, max_workers=1))
        assert rows[0][1] == "expired"      # retried past the throttle wall

    def test_gives_up_after_max_retries(self, monkeypatch):
        monkeypatch.setattr(screen_mod, "fetch_and_classify",
                            lambda url, timeout=8: ("throttled", "HTTP 403", ""))
        monkeypatch.setattr(screen_mod.time, "sleep", lambda *_: None)
        rows = list(screen_mod.classify_each(["https://x"], lambda u: u, timeout=8, max_workers=1))
        assert rows[0][1] == "throttled"


class TestIsLivenessVerifiable:
    """A URL is liveness-verifiable only if we have a working unauthenticated way
    to read it: LinkedIn /jobs/view (the guest JD endpoint) and Indeed viewjob
    URLs (the jobData GraphQL API — the page is Cloudflare-walled but the API the
    scraper already uses returns a definitive `expired` flag per job key).
    Glassdoor still has no path, so the re-check skips it."""

    def test_linkedin_view_is_verifiable(self):
        from pipeline.screen import is_liveness_verifiable
        assert is_liveness_verifiable("https://www.linkedin.com/jobs/view/4342114687/")
        assert is_liveness_verifiable("https://linkedin.com/jobs/view/eng-at-acme-555")
        # A link added by hand from a job-alert email or a search page names
        # the same job, read through the same guest endpoint.
        assert is_liveness_verifiable("https://www.linkedin.com/comm/jobs/view/4342114687/")
        assert is_liveness_verifiable(
            "https://www.linkedin.com/jobs/search/?currentJobId=4342114687")

    def test_indeed_viewjob_is_verifiable(self):
        from pipeline.screen import is_liveness_verifiable
        assert is_liveness_verifiable("https://www.indeed.com/viewjob?jk=abc123")

    def test_indeed_without_job_key_not_verifiable(self):
        from pipeline.screen import is_liveness_verifiable
        assert not is_liveness_verifiable("https://www.indeed.com/jobs?q=engineer")

    def test_glassdoor_not_verifiable(self):
        from pipeline.screen import is_liveness_verifiable
        assert not is_liveness_verifiable("https://www.glassdoor.com/job-listing/123")

    def test_empty_or_none_not_verifiable(self):
        from pipeline.screen import is_liveness_verifiable
        assert not is_liveness_verifiable("")
        assert not is_liveness_verifiable(None)


class TestIndeedLivenessAvailable:
    """Indeed's check takes its headers from jobspy, which a hosted board
    never installs. Asked by find_spec, so jobspy (and pandas behind it) is
    never imported to answer."""

    @pytest.mark.parametrize("absent", ["jobspy", "requests"])
    def test_either_missing_is_no(self, monkeypatch, absent):
        import importlib.util
        real = importlib.util.find_spec
        monkeypatch.setattr(importlib.util, "find_spec",
                            lambda name, *a: None if name == absent else real(name, *a))
        assert screen_mod.indeed_liveness_available() is False

    def test_both_present_is_yes(self, monkeypatch):
        import importlib.util
        asked = []
        monkeypatch.setattr(importlib.util, "find_spec",
                            lambda name, *a: asked.append(name) or object())
        assert screen_mod.indeed_liveness_available() is True
        assert asked == ["jobspy", "requests"]      # top-level names only

    def test_a_module_blocked_in_sys_modules_is_no(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "jobspy", None)
        assert screen_mod.indeed_liveness_available() is False


class TestTheRecheckFetchesOnlyFixedHosts:
    """A hosted board runs the re-check on a person's tracker without
    net_guard, which is sound only while every URL is_liveness_verifiable
    admits is fetched at a host the code builds — LinkedIn's guest endpoint,
    Indeed's API — and never at the host the URL names. A site added later
    that fetches the posting's own URL must pass `public_only` on a board.
    This catches one that does for URL shapes in its corpus, which holds a
    posting link of every job board the repo knows (handoff's board domains)
    and of the common applicant-tracking hosts; a site outside both adds its
    own."""

    # Posting links of the boards beyond LinkedIn and Indeed, and of ATS hosts.
    BOARD_PATHS = ["/job-listing/engineer-acme-JV_IC1_KO0,8_KE9,13.htm?jl=1009",
                   "/Job/dallas-engineer-jobs-SRCH_IL.0,6.htm?jl=1009",
                   "/partner/jobListing.htm?jobListingId=1009",
                   "/c/Acme/Job/Engineer/-in-Dallas,TX?jid=abc123",
                   "/jobs/acme-1a2b3c/engineer-4d5e6f", "/en/uae/jobs/engineer-4512345/",
                   "/job-listings-engineer-acme-dallas-0-to-1-years-010101500123",
                   "/jobdetails.asp?id=1234567", "/companies/acme/jobs/AbC123-engineer",
                   "/acme/jobs/4012345", "/acme/5f8e2c1a-1234",
                   "/en-US/External/job/Dallas/Engineer_R12345"]
    HOSTS = ["www.linkedin.com", "linkedin.com", "uk.linkedin.com", "www.indeed.com",
             "indeed.com", "de.indeed.com", "evil.example", "linkedin.com.evil.example",
             "indeed.com.evil.example", "127.0.0.1", "localhost", "[::1]",
             "192.168.1.1:8080", "metadata.google.internal", "boards.greenhouse.io",
             "jobs.lever.co", "acme.wd1.myworkdayjobs.com"]
    PATHS = ["/jobs/view/123", "/jobs/view/eng-at-acme-456/", "/comm/jobs/view/789",
             "/jobs/search/?currentJobId=321", "/viewjob?jk=abc123", "/rc/clk?jk=def456&from=x",
             "/jobs?q=x&vjk=fed789", "/linkedin.com/jobs/view/654",
             "/?next=https://www.linkedin.com/jobs/view/987", "/job-listing/111", *BOARD_PATHS]

    @classmethod
    def _hosts(cls) -> list[str]:
        """HOSTS, and every board domain handoff tags (a needle ending in a
        dot, `glassdoor.`, given a TLD), bare, with `www.` and as a lookalike."""
        from pipeline.handoff import _BOARD_DOMAINS
        boards = [n + "com" if n.endswith(".") else n for n, _ in _BOARD_DOMAINS]
        return cls.HOSTS + [h for b in boards for h in (b, f"www.{b}", f"{b}.evil.example")]

    def _off_host_fetches(self, monkeypatch) -> tuple[int, list]:
        """(how many URLs are admitted, [(url, what was fetched)] for each
        fetched anywhere but the two fixed hosts)."""
        import types
        from urllib.parse import urlsplit

        import requests
        fetched = []
        monkeypatch.setattr(screen_mod, "fetch_and_classify",
                            lambda url, timeout=8: fetched.append(url) or ("active", "", ""))
        monkeypatch.setattr(requests, "post", lambda url, **kw: fetched.append(url) or _FakeResp(
            payload=_jobdata_payload(*[(k, False) for k in re.findall(
                r'"(\w+)"', kw["json"]["query"])])))
        # jobspy's headers, without needing jobspy: a board has none.
        monkeypatch.setitem(sys.modules, "jobspy.indeed.constant",
                            types.SimpleNamespace(api_headers={}))

        admitted = [f"{scheme}://{host}{path}" for scheme in ("https", "http")
                    for host in self._hosts() for path in self.PATHS
                    if screen_mod.is_liveness_verifiable(f"{scheme}://{host}{path}")]
        off_host = []
        for url in admitted:
            fetched.clear()
            list(screen_mod.classify_liveness_each([url], lambda u: u, max_workers=1))
            assert len(fetched) == 1, (url, fetched)
            target = urlsplit(fetched[0])
            guest = (target.scheme, target.hostname) == ("https", "www.linkedin.com") \
                and target.path.startswith("/jobs-guest/jobs/api/jobPosting/")
            if not guest and fetched[0] != "https://apis.indeed.com/graphql":
                off_host.append((url, fetched[0]))
        return len(admitted), off_host

    def test_every_admitted_url_is_fetched_at_a_fixed_host(self, monkeypatch):
        admitted, off_host = self._off_host_fetches(monkeypatch)
        assert admitted > 20, "the URL corpus stopped reaching the verifiable shapes"
        assert off_host == []

    def test_a_site_added_that_fetches_its_own_host_is_caught(self, monkeypatch):
        """The likeliest next site is Glassdoor, written host-checked as both
        existing ones are; its own links are in the corpus, so admitting them
        while fetching them where they point fails the test above."""
        from urllib.parse import urlsplit
        verifiable = screen_mod.is_liveness_verifiable

        def with_glassdoor(url):
            host = (urlsplit(url or "").hostname or "").lower()
            return verifiable(url) or host == "glassdoor.com" or host.endswith(".glassdoor.com")
        monkeypatch.setattr(screen_mod, "is_liveness_verifiable", with_glassdoor)
        _, off_host = self._off_host_fetches(monkeypatch)
        assert off_host and all("glassdoor.com" in fetched for _, fetched in off_host)


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class TestFetchIndeedDescription:
    """fetch_indeed_description(url) reads one live posting's description from
    the API the re-check asks, since Indeed's page cannot be fetched."""

    URL = "https://www.indeed.com/viewjob?jk=aaa&from=serp"

    @staticmethod
    def _job(**fields):
        job = {"key": "aaa", "expired": False,
               "description": {"html": "<p>Night <b>nurse</b></p><ul><li>RN license</li></ul>"}}
        return _FakeResp(payload={"data": {"jobData": {"results": [{"job": {**job, **fields}}]}}})

    def test_a_live_posting_is_read_as_the_evaluator_reads_one(self, fake_post):
        from jobspy.util import markdown_converter
        fake_post["resp"] = self._job()
        text = screen_mod.fetch_indeed_description(self.URL)
        assert "Night **nurse**" in text and "RN license" in text and "<" not in text
        assert text == markdown_converter(
            "<p>Night <b>nurse</b></p><ul><li>RN license</li></ul>")
        (call,) = fake_post["calls"]
        assert call["url"] == "https://apis.indeed.com/graphql" and '"aaa"' in call["json"]["query"]

    @pytest.mark.parametrize("answer", [
        {"expired": True}, {"key": "bbb"}, {"description": None}, {"description": {"html": None}}])
    def test_nothing_else_is_a_description(self, fake_post, answer):
        fake_post["resp"] = self._job(**answer)
        assert screen_mod.fetch_indeed_description(self.URL) == ""

    def test_a_posting_indeed_no_longer_has(self, fake_post):
        fake_post["resp"] = _FakeResp(payload=_jobdata_payload())
        assert screen_mod.fetch_indeed_description(self.URL) == ""

    @pytest.mark.parametrize("url", ["", "https://www.linkedin.com/jobs/view/1",
                                     "https://indeed.com.evil.example/viewjob?jk=aaa"])
    def test_another_link_asks_nothing(self, fake_post, url):
        assert screen_mod.fetch_indeed_description(url) == "" and fake_post["calls"] == []

    def test_a_failed_request_raises(self, fake_post):
        fake_post["resp"] = _FakeResp(status_code=500, payload={})
        with pytest.raises(RuntimeError):
            screen_mod.fetch_indeed_description(self.URL)


def _jobdata_payload(*jobs):
    """A jobData GraphQL response body: jobs are (key, expired) pairs."""
    return {"data": {"jobData": {"results": [
        {"job": {"key": k, "expired": e}} for k, e in jobs
    ]}}}


@pytest.fixture
def fake_post(monkeypatch):
    import requests
    state = {"resp": _FakeResp(payload=_jobdata_payload()), "calls": []}

    def _post(url, headers=None, json=None, timeout=None, **kw):
        state["calls"].append(
            {"url": url, "headers": headers or {}, "json": json or {}, "timeout": timeout})
        resp = state["resp"]
        if isinstance(resp, Exception):
            raise resp
        return resp

    monkeypatch.setattr(requests, "post", _post)
    return state


class TestFetchIndeedExpiry:
    """fetch_indeed_expiry(keys) POSTs ONE jobData GraphQL batch to
    apis.indeed.com (the same endpoint + mobile-app headers the JobSpy scraper
    uses — the Cloudflare wall only guards the website, not this API) and returns
    {jk: expired} for every job the API returned. Any transport- or query-level
    failure RAISES — the caller maps that to `throttled` (couldn't read), so a
    broken request can never look like a verdict."""

    def test_returns_expired_flag_per_key(self, fake_post):
        fake_post["resp"] = _FakeResp(payload=_jobdata_payload(("aaa", False), ("bbb", True)))
        out = screen_mod.fetch_indeed_expiry(["aaa", "bbb"])
        assert out == {"aaa": False, "bbb": True}

    def test_omitted_keys_are_absent_not_guessed(self, fake_post):
        """The API silently omits a job key that no longer exists; the dict must
        reflect exactly what came back — absence semantics belong to the caller."""
        fake_post["resp"] = _FakeResp(payload=_jobdata_payload(("aaa", False)))
        out = screen_mod.fetch_indeed_expiry(["aaa", "gone"])
        assert out == {"aaa": False}

    def test_single_batched_post_with_all_keys(self, fake_post):
        screen_mod.fetch_indeed_expiry(["k1abc", "k2def", "k3ghi"])
        assert len(fake_post["calls"]) == 1
        call = fake_post["calls"][0]
        assert call["url"] == "https://apis.indeed.com/graphql"
        query = call["json"]["query"]
        assert "jobData" in query
        assert all(k in query for k in ("k1abc", "k2def", "k3ghi"))

    def test_sends_mobile_api_headers(self, fake_post):
        """The request must carry the scraper's mobile-app credentials — that's
        what sails past the anti-bot wall a browser UA + no key would hit."""
        screen_mod.fetch_indeed_expiry(["aaa"])
        headers = fake_post["calls"][0]["headers"]
        assert headers.get("indeed-api-key")
        assert headers.get("indeed-co")

    # Failure contract: every transport/shape failure surfaces as RuntimeError
    # (json decode errors wrapped too), so the classifier has ONE thing to catch
    # and map to `throttled`.

    def test_http_error_raises(self, fake_post):
        fake_post["resp"] = _FakeResp(status_code=500, payload={})
        with pytest.raises(RuntimeError):
            screen_mod.fetch_indeed_expiry(["aaa"])

    def test_graphql_errors_raise(self, fake_post):
        fake_post["resp"] = _FakeResp(payload={
            "errors": [{"message": "field 'expired' no longer exists"}],
            "data": None,
        })
        with pytest.raises(RuntimeError):
            screen_mod.fetch_indeed_expiry(["aaa"])

    def test_malformed_payload_raises(self, fake_post):
        fake_post["resp"] = _FakeResp(payload={"data": {}})
        with pytest.raises(RuntimeError):
            screen_mod.fetch_indeed_expiry(["aaa"])

    def test_non_json_body_raises(self, fake_post):
        fake_post["resp"] = _FakeResp(payload=ValueError("not json"))
        with pytest.raises(RuntimeError):
            screen_mod.fetch_indeed_expiry(["aaa"])


class TestClassifyIndeedEach:
    """classify_indeed_each(items, key_of) — the Indeed counterpart of
    classify_each, yielding the same (item, result, reason, body) shape so
    recheck's accounting loop consumes both without site logic. Verdicts:

      expired=False in the batch          -> active
      expired=True in the batch           -> expired (definitive)
      absent from a NON-EMPTY batch       -> expired (removed from Indeed —
                                             the API omits unknown keys)
      absent from an EMPTY batch          -> uncertain (can't tell 'all removed'
                                             from a silently rejected query)
      batch request raised                -> throttled for the whole chunk (no
                                             read — recheck leaves state
                                             unstamped and retries next run)
      key_of(item) is falsy               -> uncertain (defensive)

    No in-call retry (unlike the LinkedIn throttle retry): a batch failure is
    batch-wide, and the recheck's staleness state IS the retry mechanism."""

    @pytest.fixture
    def fake_expiry(self, monkeypatch):
        """Stub fetch_indeed_expiry with a scripted per-call behavior list (or a
        single dict/Exception applied to every call) + a log of key batches."""
        state = {"behavior": {}, "batches": []}

        def _expiry(keys, timeout=8):
            state["batches"].append(list(keys))
            b = state["behavior"]
            if isinstance(b, list):
                b = b[len(state["batches"]) - 1]
            if isinstance(b, Exception):
                raise b
            if b == "echo-live":
                return {k: False for k in keys}
            return b

        monkeypatch.setattr(screen_mod, "fetch_indeed_expiry", _expiry, raising=False)
        state["behavior"] = "echo-live"
        return state

    @staticmethod
    def _classify(items, **kw):
        rows = list(screen_mod.classify_indeed_each(
            items, lambda it: it.get("jk"), **kw))
        return {id(item): (item, result, reason, body) for item, result, reason, body in rows}

    def test_live_key_is_active(self, fake_expiry):
        item = {"jk": "aaa"}
        _, result, reason, body = self._classify([item])[id(item)]
        assert result == "active"
        assert body == ""

    def test_expired_key_is_expired(self, fake_expiry):
        fake_expiry["behavior"] = {"aaa": True}
        item = {"jk": "aaa"}
        _, result, reason, _ = self._classify([item])[id(item)]
        assert result == "expired"
        assert "expired" in reason.lower()

    def test_absent_from_nonempty_batch_is_expired(self, fake_expiry):
        """A key the API omitted while returning others is definitively gone —
        the bogus-key probe confirmed silent omission is the removal signal."""
        fake_expiry["behavior"] = {"aaa": False}          # bbb omitted
        keep, gone = {"jk": "aaa"}, {"jk": "bbb"}
        out = self._classify([keep, gone])
        assert out[id(keep)][1] == "active"
        assert out[id(gone)][1] == "expired"
        assert "removed" in out[id(gone)][2].lower()

    def test_absent_from_empty_batch_is_uncertain(self, fake_expiry):
        """An empty result set could be 'every key removed' OR a silently
        rejected query — never discard on it."""
        fake_expiry["behavior"] = {}
        item = {"jk": "aaa"}
        _, result, _, _ = self._classify([item])[id(item)]
        assert result == "uncertain"

    def test_failed_batch_throttles_whole_chunk(self, fake_expiry):
        fake_expiry["behavior"] = RuntimeError("api down")
        a, b = {"jk": "aaa"}, {"jk": "bbb"}
        out = self._classify([a, b])
        assert out[id(a)][1] == "throttled"
        assert out[id(b)][1] == "throttled"

    def test_failed_batch_does_not_abort_later_chunks(self, fake_expiry):
        """Per-chunk containment, mirroring classify_each's per-item containment:
        one failed batch must not strand the rest of the sweep."""
        fake_expiry["behavior"] = [RuntimeError("blip"), "echo-live"]
        items = [{"jk": f"k{i}"} for i in range(4)]
        out = self._classify(items, chunk_size=2)
        assert [out[id(it)][1] for it in items] == \
            ["throttled", "throttled", "active", "active"]
        assert len(fake_expiry["batches"]) == 2

    def test_chunks_keys_in_input_order(self, fake_expiry):
        items = [{"jk": f"k{i}"} for i in range(5)]
        self._classify(items, chunk_size=2)
        assert fake_expiry["batches"] == [["k0", "k1"], ["k2", "k3"], ["k4"]]

    def test_item_without_key_is_uncertain_and_not_queried(self, fake_expiry):
        keyless, keyed = {"nope": 1}, {"jk": "aaa"}
        out = self._classify([keyless, keyed])
        assert out[id(keyless)][1] == "uncertain"
        assert out[id(keyed)][1] == "active"
        assert all("aaa" == k for batch in fake_expiry["batches"] for k in batch)

    def test_empty_items_makes_no_requests(self, fake_expiry):
        assert list(screen_mod.classify_indeed_each([], lambda it: it.get("jk"))) == []
        assert fake_expiry["batches"] == []

    def test_import_error_propagates_not_throttled(self, fake_expiry):
        """A missing dependency (jobspy/requests not installed — e.g. a UI-only
        venv) is permanent for this process: masking it as a retryable
        `throttled` would re-queue the whole backlog forever behind a 'will
        retry' that never can. It must surface as the real error instead."""
        fake_expiry["behavior"] = ImportError("No module named 'jobspy'")
        with pytest.raises(ImportError):
            list(screen_mod.classify_indeed_each([{"jk": "aaa"}], lambda it: it.get("jk")))


class TestClassifyLivenessEach:
    """The site router must be safe for any iterable input: it materializes
    `items` once, so a one-shot iterator (generator) classifies every item
    instead of silently losing whichever partition is built second."""

    def test_generator_input_classifies_every_item(self, monkeypatch):
        monkeypatch.setattr(screen_mod, "fetch_and_classify",
                            lambda url, timeout=8: ("active", "ok", "<html/>"))
        monkeypatch.setattr(screen_mod, "fetch_indeed_expiry",
                            lambda keys, timeout=8: {k: False for k in keys})
        items = iter([
            {"url": "https://www.linkedin.com/jobs/view/111"},
            {"url": "https://www.indeed.com/viewjob?jk=abc123def4567890"},
            {"url": "https://www.linkedin.com/jobs/view/222"},
        ])
        rows = list(screen_mod.classify_liveness_each(
            items, lambda it: it["url"], timeout=8, max_workers=1))
        assert len(rows) == 3
        assert all(result == "active" for _, result, _, _ in rows)


class TestScreenEmptyOutputShape:
    """Every "nothing survived" exit writes zero bytes, not a header.

    A header-only file is not zero bytes, so bridge's "did upstream produce
    anything" test read one as a file with content. pipeline.rowio is the shared
    answer; these pin both exits that used to write one.
    """

    def _cfg(self, tmp_path):
        cfg = tmp_path / "search.yml"
        write_screen_config(cfg, liveness=True)
        return cfg

    def _filtered(self, tmp_path, urls):
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, [
            {"title": f"Eng {i}", "company": "Acme", "job_url": u, "relevance_score": 8}
            for i, u in enumerate(urls)
        ])
        return filtered

    def test_all_seen_exit_truncates(self, tmp_path, monkeypatch, career_ops_dir):
        url = "https://www.indeed.com/viewjob?jk=seen"
        (career_ops_dir / "data" / "scan-history.tsv").write_text(
            "url\tfirst_seen\tportal\ttitle\tcompany\tstatus\n"
            f"{url}\t2026-01-01\tjobspy\teng\tacme\tadded\n",
            encoding="utf-8",
        )
        filtered = self._filtered(tmp_path, [url])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        run(self._cfg(tmp_path), career_ops_dir)

        assert filtered.read_text(encoding="utf-8") == ""

    def test_everything_dropped_exit_truncates(self, tmp_path, monkeypatch):
        # The exit the issue didn't name: `kept` is empty when liveness drops
        # every job, and that wrote a header too.
        filtered = self._filtered(tmp_path, ["https://expired-a.com", "https://expired-b.com"])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        monkeypatch.setattr(screen_mod, "fetch_and_classify",
                            lambda url, timeout=8: ("expired", "HTTP 404", ""))

        run(self._cfg(tmp_path))

        assert filtered.read_text(encoding="utf-8") == ""

    def test_everything_held_exit_truncates(self, tmp_path, monkeypatch):
        # The other way `kept` empties, and the likelier one in production:
        # LinkedIn rate-limits a burst and every posting comes back a sign-in
        # wall. It takes a different branch from "dropped" — `continue` before
        # kept.append, no dead_entries, no scan-history write — so the dropped
        # test alone would ship a regression in the held path.
        filtered = self._filtered(tmp_path, ["https://a.com", "https://b.com"])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        monkeypatch.setattr(screen_mod, "fetch_and_classify",
                            lambda url, timeout=8: ("throttled", "sign-in wall", ""))

        run(self._cfg(tmp_path))

        assert filtered.read_text(encoding="utf-8") == ""

    def test_a_header_only_file_is_converged_to_zero_bytes(self, tmp_path, monkeypatch):
        # Reading it as empty is half the contract; the other half is that a
        # producer leaves exactly zero bytes. Without this the stale shape
        # survives every later --skip-filter run.
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text("title,company,job_url,relevance_score\n", encoding="utf-8")
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)

        run(self._cfg(tmp_path))

        assert filtered.read_text(encoding="utf-8") == ""

    def test_a_missing_file_is_not_created(self, tmp_path, monkeypatch):
        missing = tmp_path / "filtered_jobs.csv"
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", missing)

        assert run(self._cfg(tmp_path)) == 0
        assert not missing.exists()

    def test_a_header_only_file_left_by_an_older_run_is_read_as_empty(
        self, tmp_path, monkeypatch
    ):
        # Upgrade path: the shape screen used to write may still be on disk.
        # Asserted as "no posting was fetched" rather than "returned 0" — the
        # liveness-disabled path and a clean run return 0 too, so the return
        # code alone would pass for reasons unrelated to the claim.
        filtered = tmp_path / "filtered_jobs.csv"
        filtered.write_text("title,company,job_url,relevance_score\n", encoding="utf-8")
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        monkeypatch.setattr(screen_mod, "fetch_and_classify",
                            lambda *a, **kw: pytest.fail("fetched a posting for a file with no rows"))

        assert run(self._cfg(tmp_path)) == 0


class TestLivenessNotPermanentlyDead:
    """A posting is recorded `screened-dead` in scan-history.tsv — permanently,
    across every future run — only on an `expired` verdict. These are the cases
    that used to reach `expired` through the "insufficient content" fallthrough
    despite carrying no evidence the posting was gone."""

    CLOUDFLARE = CLOUDFLARE_WALL

    @pytest.mark.parametrize("status", [500, 502, 503, 504, 520])
    def test_server_error_holds_rather_than_expires(self, status):
        """A 5xx is the site being broken, not the posting being removed. Its
        error page is short and has no apply control, so it used to land on
        `insufficient content` -> expired. `throttled` and not `uncertain`:
        uncertain KEEPS the row and the caller mines the body for a missing
        description, which would make an nginx error page the job description."""
        result, _ = classify_liveness(status, "https://x/j/1", "<html>502 Bad Gateway</html>")
        assert result == "throttled"

    def test_bot_challenge_served_200_is_throttled(self):
        """Cloudflare answers the challenge with HTTP 200, so the status-based
        throttle check never sees it."""
        result, reason = classify_liveness(200, "https://x/j/1", self.CLOUDFLARE)
        assert result == "throttled"
        assert "anti-bot" in reason

    def test_live_posting_wins_over_challenge_wording(self):
        """The bot-challenge patterns are matched against the whole page, JD
        prose included. A posting that carries an apply control is live, whatever
        its copy says — a false `throttled` holds the row on every run, so the
        job is never evaluated at all."""
        body = ("<html><body>" + "Great infra role. " * 30 +
                "It takes just a moment to apply. We use Ray for training."
                "<button>Apply now</button></body></html>")
        result, _ = classify_liveness(200, "https://x/j/1", body)
        assert result == "active"

    def test_bare_ray_mention_is_not_a_challenge(self):
        """"Ray" without Cloudflare's hex id is an ML framework, not a wall."""
        body = "<html><body>" + "We use Ray and Kubernetes. " * 20 + "</body></html>"
        result, _ = classify_liveness(200, "https://x/j/1", body)
        assert result != "throttled"



class TestThrottleRetryScope:
    """`throttled` covers situations that behave nothing alike, and only some are
    worth hitting again soon. Retrying the rest triples the burst into the
    limiter the recheck budget exists to cap — and against an anti-bot wall it
    deepens the block we are already under."""

    @pytest.mark.parametrize("status,body", [(403, ""), (429, ""), (999, "")])
    def test_rate_limiter_is_transient(self, status, body):
        result, reason = classify_liveness(status, "https://x/j/1", body)
        assert screen_mod.transient_throttle(result, reason)

    def test_upstream_api_outage_is_transient(self):
        """Classified by the Indeed jobData path, not classify_liveness — and as
        transient as a rate limit. An ALLOWLIST of retryable reasons silently
        reclassified it, which is why the predicate is a denylist."""
        assert screen_mod.transient_throttle("throttled", "jobData request failed: api down")

    @pytest.mark.parametrize("status,body", [
        (502, "<html>502 Bad Gateway</html>"),
        (200, CLOUDFLARE_WALL),
        (200, "<html></html>"),
    ])
    def test_persistent_conditions_are_not(self, status, body):
        result, reason = classify_liveness(status, "https://x/j/1", body)
        assert result == "throttled"
        assert not screen_mod.transient_throttle(result, reason)

    def test_only_a_throttle_can_be_transient(self):
        for verdict in ("active", "expired", "uncertain"):
            assert not screen_mod.transient_throttle(verdict, "anything")


class TestExpiredRequiresPositiveEvidence:
    """The invariant, not its instances: `expired` is the only verdict that
    writes `screened-dead` — permanent, never re-checked — so it must be
    reachable ONLY from a signal that says the posting is gone. Everything else
    resolves non-fatally. Guards the rule so the next ported case can't quietly
    re-open the fallthrough that 5xx, bot walls and redirect-off-posting all
    reached."""

    KILLS = {
        "404": (404, "https://x/j/1", ""),
        "410": (410, "https://x/j/1", ""),
        "error redirect": (200, "https://x/jobs?error=true", "x" * 400),
        "closure banner": (200, "https://x/j/1", "x " * 200 + "This job is no longer available"),
        "listing page": (200, "https://x/j/1", "x " * 200 + "42 jobs found"),
    }
    SPARES = {
        "live JD": (200, "https://x/j/1", "Great role. " * 40 + "<button>Apply</button>"),
        "rate limiter": (429, "https://x/j/1", ""),
        "server error": (502, "https://x/j/1", "<html>502 Bad Gateway</html>"),
        "bot challenge": (200, "https://x/j/1", CLOUDFLARE_WALL),
        "unreadable body": (200, "https://x/j/1", "<html></html>"),
        "no apply control": (200, "https://x/j/1", "This is a job listing. " * 30),
    }

    @pytest.mark.parametrize("name", list(KILLS))
    def test_positive_evidence_expires(self, name):
        assert classify_liveness(*self.KILLS[name])[0] == "expired"

    @pytest.mark.parametrize("name", list(SPARES))
    def test_everything_else_is_non_fatal(self, name):
        verdict = classify_liveness(*self.SPARES[name])[0]
        assert verdict != "expired", f"{name} would be recorded permanently dead"


class TestRemoteConsistencyGuard:
    """After the description backfill, screen re-runs filter's remote-
    consistency guard (pipeline.remote_signal): most LinkedIn rows arrive with
    no JD, so this is the first time they can be judged. A remote-only row
    judged on-site elsewhere is dropped and recorded `screened-offsite`."""

    ONSITE_PAGE = (
        '<html><body>Apply now! <div class="show-more-less-html__markup">'
        + "Patient Access Representative, on-site at Spartanburg Regional. " * 10
        + "</div></body></html>"
    )
    REMOTE_PAGE = (
        '<html><body>Apply now! <div class="show-more-less-html__markup">'
        + "Patient Access Representative. This role is fully remote. " * 10
        + "</div></body></html>"
    )

    # What it says about working remotely is in its second block (#326).
    REMOTE_IN_A_LATER_BLOCK = (
        '<html><body>Apply now! <div class="show-more-less-html__markup"><div>'
        + "Acme has served its community for thirty years. " * 10
        + "</div><div>This role is fully remote.</div></div></body></html>"
    )

    def _cfg(self, tmp_path, guard=None, filter_extra=""):
        cfg = tmp_path / "search.yml"
        flag = "" if guard is None else f"  remote_requires_mention: {guard}\n"
        cfg.write_text(
            "searches:\n"
            "  - {name: dfw, location: 'Dallas, TX', hours_old: 24}\n"
            "  - {name: remote, location: United States, is_remote: true}\n"
            f"filter:\n{flag}{filter_extra}"
            "screen:\n  liveness: true\n  liveness_timeout: 8\n",
            encoding="utf-8",
        )
        return cfg

    def _row(self, url, location, remote_only="True", is_remote="True", description=""):
        return {"title": "Rep", "company": "Acme", "job_url": url, "description": description,
                "relevance_score": 8, "location": location, "is_remote": is_remote,
                "remote_only": remote_only}

    def _rows(self, filtered):
        if not filtered.read_text(encoding="utf-8"):
            return {}
        with open(filtered, newline="", encoding="utf-8") as f:
            return {r["job_url"]: r for r in csv.DictReader(f)}

    def test_post_backfill_drop_is_recorded_offsite(self, tmp_path, monkeypatch, mocker, capsys):
        cfg = self._cfg(tmp_path)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            self._row("https://far.com", "Spartanburg, SC"),
            self._row("https://live.com", "Dallas, TX", remote_only="False", is_remote="False"),
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        career_ops = tmp_path / "career-ops"
        (career_ops / "data").mkdir(parents=True)
        mocker.patch.object(screen_mod, "fetch_and_classify",
                            return_value=("active", "apply control visible", self.ONSITE_PAGE))

        assert run(cfg, career_ops_path=career_ops) == 1

        rows = self._rows(filtered)
        assert set(rows) == {"https://live.com"}
        hist = (career_ops / "data" / "scan-history.tsv").read_text(encoding="utf-8")
        lines = [ln for ln in hist.splitlines() if ln.strip()]
        assert len(lines) == 2
        assert lines[1].startswith("https://far.com\t") and lines[1].endswith("\tscreened-offsite")
        assert "https://live.com" not in hist
        out = capsys.readouterr().out
        assert "dropped remote-pass on-site posting: Acme · Rep · Spartanburg, SC" in out
        assert "offsite: 1" in out

    def test_a_role_that_says_remote_in_a_later_block_is_kept(self, tmp_path, monkeypatch, mocker):
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [self._row("https://far.com", "Tampa, FL")])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("active", "apply control visible", self.REMOTE_IN_A_LATER_BLOCK))

        assert run(self._cfg(tmp_path)) == 0
        assert "fully remote" in self._rows(filtered)["https://far.com"]["description"]

    def test_a_later_run_skips_the_offsite_url_before_fetching(self, tmp_path, monkeypatch, mocker):
        cfg = self._cfg(tmp_path)
        filtered = tmp_path / "filtered_jobs.csv"
        career_ops = tmp_path / "career-ops"
        (career_ops / "data").mkdir(parents=True)
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        fetch_spy = mocker.patch.object(
            screen_mod, "fetch_and_classify",
            return_value=("active", "apply control visible", self.ONSITE_PAGE))

        write_filtered_csv(filtered, DESC_COLS, [self._row("https://far.com", "Spartanburg, SC")])
        run(cfg, career_ops_path=career_ops)
        assert fetch_spy.call_count == 1

        write_filtered_csv(filtered, DESC_COLS, [self._row("https://far.com", "Spartanburg, SC")])
        fetch_spy.reset_mock()
        run(cfg, career_ops_path=career_ops)
        assert fetch_spy.call_count == 0

    def test_a_backfilled_jd_that_mentions_remote_keeps_the_row_remote(self, tmp_path, monkeypatch, mocker):
        cfg = self._cfg(tmp_path)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [self._row("https://far.com", "Spartanburg, SC")])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        mocker.patch.object(screen_mod, "fetch_and_classify",
                            return_value=("active", "apply control visible", self.REMOTE_PAGE))

        assert run(cfg) == 0

        rows = self._rows(filtered)
        assert rows["https://far.com"]["is_remote"] == "True"
        assert "fully remote" in rows["https://far.com"]["description"]

    def test_a_local_onsite_row_is_kept_with_is_remote_corrected(self, tmp_path, monkeypatch, mocker):
        cfg = self._cfg(tmp_path)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [self._row("https://dal.com", "Dallas, TX")])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        mocker.patch.object(screen_mod, "fetch_and_classify",
                            return_value=("active", "apply control visible", self.ONSITE_PAGE))

        assert run(cfg) == 0

        assert self._rows(filtered)["https://dal.com"]["is_remote"] == "False"

    def test_no_career_ops_path_still_drops_but_records_nothing(self, tmp_path, monkeypatch, mocker):
        from pipeline import remote_signal
        cfg = self._cfg(tmp_path)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [self._row("https://far.com", "Spartanburg, SC")])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        mocker.patch.object(screen_mod, "fetch_and_classify",
                            return_value=("active", "apply control visible", self.ONSITE_PAGE))

        assert run(cfg) == 1

        assert filtered.read_text(encoding="utf-8") == ""
        assert not (tmp_path / "career-ops").exists()
        with open(remote_signal.DROPPED_PATH, newline="", encoding="utf-8") as f:
            dropped = list(csv.DictReader(f))
        assert [(r["job_url"], r["dropped_by"]) for r in dropped] == [("https://far.com", "screen")]

    def test_config_flag_false_disables_the_guard_here_too(self, tmp_path, monkeypatch, mocker):
        cfg = self._cfg(tmp_path, guard="false")
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [self._row("https://far.com", "Spartanburg, SC")])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        mocker.patch.object(screen_mod, "fetch_and_classify",
                            return_value=("active", "apply control visible", self.ONSITE_PAGE))

        assert run(cfg) == 0

        assert self._rows(filtered)["https://far.com"]["is_remote"] == "True"

    def test_an_onsite_row_in_a_negative_location_is_dropped(self, tmp_path, monkeypatch, mocker, capsys):
        # Board-flagged remote but NOT remote-only (a local pass returned it
        # too — LinkedIn's city-scoped search hands back flagged-remote rows
        # from anywhere), no JD at filter time, so filter passed it through
        # the remote bypass. The backfilled JD turns it on-site, and an
        # on-site row in a `negative_locations` place is one filter would have
        # refused had the JD been there; screen owes it the same checks.
        from pipeline import remote_signal
        cfg = self._cfg(tmp_path, filter_extra="  negative_locations: [SC]\n")
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            self._row("https://far.com", "Spartanburg, SC", remote_only="False"),
            self._row("https://dal.com", "Dallas, TX", remote_only="False"),
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        career_ops = tmp_path / "career-ops"
        (career_ops / "data").mkdir(parents=True)
        mocker.patch.object(screen_mod, "fetch_and_classify",
                            return_value=("active", "apply control visible", self.ONSITE_PAGE))

        assert run(cfg, career_ops_path=career_ops) == 1

        rows = self._rows(filtered)
        assert set(rows) == {"https://dal.com"}
        assert rows["https://dal.com"]["is_remote"] == "False"
        hist = (career_ops / "data" / "scan-history.tsv").read_text(encoding="utf-8")
        lines = [ln for ln in hist.splitlines() if ln.strip()]
        assert len(lines) == 2
        assert lines[1].startswith("https://far.com\t") and lines[1].endswith("\tscreened-offsite")
        out = capsys.readouterr().out
        assert "on-site in an ineligible location: Acme · Rep · Spartanburg, SC" in out
        assert "offsite: 0, ineligible: 1" in out
        with open(remote_signal.DROPPED_PATH, newline="", encoding="utf-8") as f:
            dropped = list(csv.DictReader(f))
        assert [(r["job_url"], r["dropped_by"]) for r in dropped] == [("https://far.com", "screen")]

    def test_an_onsite_row_outside_the_eligible_allowlist_is_dropped(self, tmp_path, monkeypatch, mocker):
        cfg = self._cfg(tmp_path, filter_extra="  eligible_locations: [TX]\n")
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            self._row("https://far.com", "Spartanburg, SC", remote_only="False"),
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        mocker.patch.object(screen_mod, "fetch_and_classify",
                            return_value=("active", "apply control visible", self.ONSITE_PAGE))

        assert run(cfg) == 1
        assert filtered.read_text(encoding="utf-8") == ""

    def test_the_location_checks_are_not_re_run_on_a_row_the_guard_left_alone(self, tmp_path, monkeypatch, mocker):
        # A row filter already passed as on-site (no remote claim) meets the
        # location checks in filter; a genuinely remote one bypasses them
        # there and keeps bypassing them here. Neither is judged again — the
        # negative list below would refuse both by location if it were.
        cfg = self._cfg(tmp_path, filter_extra="  negative_locations: [SC]\n")
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            self._row("https://plain.com", "Spartanburg, SC", remote_only="False", is_remote="False"),
            self._row("https://remote.com", "Spartanburg, SC", remote_only="False"),
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        mocker.patch.object(screen_mod, "fetch_and_classify",
                            return_value=("active", "apply control visible", self.REMOTE_PAGE))

        assert run(cfg) == 0
        assert set(self._rows(filtered)) == {"https://plain.com", "https://remote.com"}

    def test_a_row_with_no_remote_claim_is_never_judged(self, tmp_path, monkeypatch, mocker):
        cfg = self._cfg(tmp_path)
        filtered = tmp_path / "filtered_jobs.csv"
        write_filtered_csv(filtered, DESC_COLS, [
            self._row("https://far.com", "Spartanburg, SC", remote_only="False", is_remote="False"),
        ])
        monkeypatch.setattr(screen_mod, "FILTERED_PATH", filtered)
        mocker.patch.object(screen_mod, "fetch_and_classify",
                            return_value=("active", "apply control visible", self.ONSITE_PAGE))

        assert run(cfg) == 0
        assert set(self._rows(filtered)) == {"https://far.com"}


class TestPublicOnlyIsOptIn:
    """`public_only` exists for hosted owner mode's Add-Job. Every other caller
    — the screen stage, the liveness re-check, cover letters, the local UI —
    passes (url, timeout) and must fetch exactly as before, without the guard
    that would refuse a local test server or a corporate intranet posting."""

    def test_the_default_never_consults_the_guard(self, monkeypatch):
        from types import SimpleNamespace

        import requests

        from pipeline import net_guard

        def boom(*args, **kwargs):
            raise AssertionError("the default fetch must not consult net_guard")

        monkeypatch.setattr(net_guard, "check_url", boom)
        monkeypatch.setattr(net_guard, "guarded_session", boom)
        page = "<html><body>" + "x" * 400 + "<button>Apply now</button></body></html>"
        seen = {}

        def fake_get(self, url, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(url=url, status_code=200, text=page)

        monkeypatch.setattr(requests.Session, "get", fake_get)
        got = screen_mod.fetch_and_classify("http://127.0.0.1/job", timeout=8)
        assert got == ("active", "apply control visible", page)
        assert seen["allow_redirects"] is True

    def test_public_only_is_keyword_only(self):
        # Positional, a stray third argument from an old caller would switch
        # the guard on (or off) by accident.
        with pytest.raises(TypeError):
            screen_mod.fetch_and_classify("http://127.0.0.1/job", 8, True)
