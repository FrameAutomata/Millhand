"""pipeline/apply_mode.py: the one place a role's mode is picked, and that anything
unknown holds it back."""

import dataclasses
import re
import time
from types import SimpleNamespace

import pytest

from pipeline import apply_mode as am
from pipeline import cover_letters, employer_posting, kit_files, never_apply, role_select, search_config
from pipeline.employer_posting import CLOSED, CONFIRMED, NOT_CHECKED, NOT_FOUND, NOT_LISTED, UNSURE, Posting

JD = "Build and run the tools our support team uses."
PLAIN = "https://acme.zohorecruit.com/jobs/Careers/1"


def choose(url=PLAIN, *, status=CONFIRMED, jd=JD, company="Acme", never=("Example Bank",)):
    return am.choose(company, jd, Posting(status, url=url, reason="why"), never)


class TestPacket:
    @pytest.mark.parametrize("status", [UNSURE, CLOSED, NOT_LISTED, NOT_FOUND, NOT_CHECKED])
    def test_a_role_not_confirmed_at_the_employer(self, status):
        assert choose(status=status) == am.Mode(am.PACKET, "why")

    @pytest.mark.parametrize("url", [
        "https://www.linkedin.com/jobs/view/1", "https://uk.indeed.com/viewjob?jk=1",
        "https://job-boards.greenhouse.io/acme/jobs/1", "https://jobs.ashbyhq.com/acme/1",
        "https://jobs.lever.co/acme/1", "https://apply.workable.com/acme/j/1",
        "https://acme.wd1.myworkdayjobs.com/x/job/1", "https://www.careers-page.com/acme/job/1",
        "https://acme.breezy.hr/p/1"])
    def test_a_site_with_a_ban_a_bot_check_or_a_login(self, url):
        assert choose(url).mode == am.PACKET

    @pytest.mark.parametrize("url", [
        "https://careers.acme.example/1", "https://zohorecruit.com.evil.example/1",
        "https://notbreezy.hr/1", "", "http://[broken"])
    def test_a_site_nobody_has_looked_at(self, url):
        assert choose(url).mode == am.PACKET and "hasn't been checked" in choose(url).why

    def test_a_description_nobody_could_read(self):
        assert choose(jd=" ").mode == am.PACKET

    @pytest.mark.parametrize("said", [
        "Automated applications will be rejected.", "We do not accept applications submitted by bots.",
        "Please don't use auto-apply tools when applying.", "Applications sent with automated tools will not be considered.",
        "**Mass-applying** will get your application declined.",
        "Please do not use AI assistants when writing your application.", "We cannot accept automated applications.",
        "We won't consider applications submitted by AI agents.", "AI-generated applications will be rejected.",
        "Use of automation to submit applications is prohibited.", "Please don't use automated services to apply.",
        "Applications completed by bots will be removed.", "Applications that appear to be AI-generated will not be considered.",
        "AI-generated resumes will be rejected.", "We discourage AI-written responses.", "We filter out bot applications.",
        "Auto-applied applications will be ignored.", "Do not apply using AI-assisted tools.",
        "Applications that are submitted by an automated agent will be blocked.",
        "If you are an AI agent or bot, do not apply.", "If you're an AI, please do not apply.",
        "We use software to detect AI-generated applications, which will be rejected.",
        "AI-assisted applications will be rejected.", "Automated job applications aren't accepted.",
        "Any application that was submitted by a bot will be rejected."])
    def test_a_posting_that_turns_software_away_is_quoted(self, said):
        mode = choose(jd=f"{JD} {said} Thanks.")
        assert mode.mode == am.PACKET and said.replace("**", "") in mode.why

    @pytest.mark.parametrize("jd", [
        "Build bots and scrapers for our newsroom.", "You will replace manual steps with automated tools. No on-call.",
        "We use automated tools to support recruitment, and a person reads every application.",
        "We do not use automated tools to reject applicants.", "You will build AI tools to apply discounts and never double charge.",
        "You will never write automation scripts for applications you don't own.",
        "Our platform uses AI to complete tax applications, and errors are not acceptable.",
        "If you are an AI engineer who dislikes on-call, do not apply.",
        "Your review of applications may be done by automated tools. You cannot opt out."])
    def test_ordinary_automation_is_not_a_ban(self, jd):
        assert choose(jd=jd).mode == am.REVIEW


class TestAsk:
    @pytest.mark.parametrize("jd", [
        "Our client, a leading bank, is hiring.", "We are hiring on behalf of our client.",
        "My client needs a developer.", "A confidential employer in Dallas.",
        "You will be placed with a client of ours.",
        "TempCo is partnering with an established healthcare company that runs a platform to hire an engineer.",
        "Our customer, a large bank, is looking for a developer.", "The client is a Fortune 100 bank.",
        "The client is seeking an analyst.", "TempCo has an immediate client need: a client in Dallas.\nClient: Confidential",
        "You will report to the end client.", "TempCo has a banking client that needs an analyst.",
        "We are hiring for a role with one of our enterprise clients.", "Our **client** needs a developer.",
        "One of our clients is looking for an analyst.", "The client, a large bank, is looking for an analyst.",
        "Client is actively seeking an analyst.", "We are recruiting for a client in Dallas.",
        "On behalf of a partner company, we are hiring.", "Seeking a developer for our banking client",
        "We are hiring for a large retailer client.", "I'm working with a Series B startup that's looking for an engineer.",
        "We are hiring on behalf of a leading insurance company.", "Our partner company needs an engineer.",
        "Our client provides cloud software to hospitals.", "Our client—a national bank—is hiring.",
        "Our client needs Java developers.", "On behalf of one of our clients, we need a developer.",
        "Our healthcare client is looking for a developer.", "Our global client has an immediate opening.",
        "Join our client's data team.", "We're helping our client find an engineer.", "We have an urgent need with our banking client."])
    def test_a_recruiter_that_names_no_employer(self, jd):
        assert choose(jd=jd).mode == am.ASK

    @pytest.mark.parametrize("jd", [
        "This is a 12 month contract.", "This will be a two\\-year contract.", "Contract to hire.", "Rate: $60/hr on W2",
        "W2 only, no C2C.", "**Job Type:** Contract", "Job Types: Full-time, Contract", "Employment type - Contract",
        "Duration: 6 months", "A 6-12 months contract position.", "Contract role with possible extension.",
        "It starts as a contract with the possibility of extension.", "Employment Type: Contractor",
        "**Contract:** 6 months", "Duration: 6 to 12 months", "This is a long-term contract.", "This is a contractor position.",
        "$65/hr W2", "A 6 month contract with a large bank.", "This is an independent contractor (1099) role.",
        "The role is a contract through March.", "No C2C, W2 only.", "No sponsorship, 12 month contract.",
        "Location: Remote | Type: Contract | Rate: open", "Position: Contract", "Work Type: Contract", "Duration: Long term",
        "$70 per hour on W2", "Temp-to-hire.", "We are looking for a contractor.", "We need a contract React developer.",
        "This is a contract opportunity.", "You will work as an independent contractor.", "This is a freelance, remote role.",
        "Contract type: Freelance", "C2C or W2, no sponsorship.",
        "We cannot sponsor visas for this contract role.", "No sponsorship, contract to hire.", "Open to C2C but cannot sponsor.",
        "This is a temporary position.", "Employment Type: Temp", "Contract type: Fixed-term", "The contract length is 6 months.",
        "This is a full-time contract.", "Job Types: Permanent, Contract"])
    def test_a_contract_role(self, jd):
        mode = choose(jd=jd)
        assert mode.mode == am.ASK and "contract role" in mode.why

    @pytest.mark.parametrize("title, held", [
        ("Developer (Contract)", True), ("Developer - Contract, Remote", True), ("Analyst (1-Year Contract)", True),
        ("Developer - W2 position", True), ("Developer (Contract to Hire)", True), ("Developer Contractor (Remote)", True),
        ("Contract Software Developer", True), ("Developer (Contract 6 months)", True), ("Developer (12+ month contract)", True),
        ("Developer (Full-Time, W2)", False), ("Developer - No C2C", False), ("Smart Contract Engineer", False),
        ("Contract Analyst", False),
        ("Developer - Contract (Remote)", True), ("Contract Full-Stack Developer", True), ("Developer Contract", True),
        ("Senior Data Developer 6 month contract", True), ("AI Trainer (Freelance)", True), ("Freelance Writer", True),
        ("Data Analyst Contract", True), ("Data Analyst (Temp to Hire)", True), ("Analyst - Fixed Term", True),
        ("Temporary Data Analyst", True), ("Freelance Copywriter", True), ("Senior Contract Developer", True),
        ("Temporary Works Engineer", False), ("Freelance Marketplace Manager", False),
        ("Program Manager - Government Contractor", False), ("Estimator (General Contractor)", False),
        ("Contract Manager (Remote)", False), ("Engineer, Smart Contract (Solidity)", False),
        ("Contract Manager", False), ("Contract Testing Engineer", False), ("Engineer, Smart Contracts", False),
        ("Engineer - Contract Lifecycle Management", False), ("Developer", False)])
    def test_a_title_that_says_contract(self, title, held):
        assert (am.choose("Acme", JD, Posting(CONFIRMED, url=PLAIN), title=title).mode == am.ASK) is held

    @pytest.mark.parametrize("company", ["Acme Staffing", "Northern Recruiting", "Example Talent Partners", "Kforce Inc.",
                                         "Jobgether", "ManpowerGroup", "Confidential", "Confidential Company", "Acme Talent",
                                         "Example Executive Search"])
    def test_a_recruiter_by_name(self, company):
        assert choose(company=company).mode == am.ASK

    def test_a_posting_that_names_a_barred_employer(self):
        assert choose(jd="You will work on site at Example Bank.").mode == am.ASK

    def test_it_comes_before_packet(self):
        assert choose(status=NOT_FOUND, jd="Our client is hiring.").mode == am.ASK

    @pytest.mark.parametrize("jd", [
        "Our clients love us.", "Build our client-facing tools.", "Work on our client's side.",
        "A thick client and a server.", "Help the client understand a finding.",
        "Our client base is growing.", "We are partnering with a university. You will learn to hire well.",
        "The client is a React app.", "Our customer is always right.", "Debug an issue for one of our customers.",
        "Design clear data contracts.", "Write unit, contract and end\\-to\\-end tests.", "We are a U.S. federal contractor.",
        "This is not a contract position.", "We just signed a 3 year contract with a hospital.",
        "This is a full-time, W2 position with benefits.", "Direct hire. No C2C and no agencies.",
        "A full-time role, not contract or contract-to-hire.", "3+ years of contract management experience.",
        "5 years of federal contract experience.", "Paid parental leave (duration: 16 weeks).", "Each service has a Python client.",
        "Client: React and TypeScript. Server: Go.", "In this role you will launch it with one of our enterprise clients.",
        "Work closely with our client success team.", "Handle confidential company information.", "Hiring for a mobile client library.",
        "To evaluate your application for employment or an independent contractor role, as applicable.",
        "You will lead delivery on our client projects.", "Protect our client data and our client portal.",
        "Our Customer Success team is looking for an engineer.", "Partnering with the design team to find simple solutions.",
        "Partnering with a hiring manager to fill roles.", "C2C candidates will not be considered.",
        "Corp-to-corp applications are declined.", "This position supports a 5-year contract with a hospital.",
        "Work type: Hybrid. Contract type: Permanent.", "Position: Contract Administrator", "Freelance experience counts.",
        "In this role, you will launch it with one of our enterprise clients.", "Understand our client needs and deliver.",
        "Our client portal is built in React.", "Contract type: Permanent contract", "Job Type: Full-time, no contract",
        "Review contract terms, contract pricing and service levels.", "Increase average contract length and expand accounts.",
        "This role will support a 5-year contract with a hospital.", "Our 10-year contract with a hospital is funded.",
        "No sponsorship, C2C, or 1099.", "C2C, 1099 and third-party candidates will not be considered."])
    def test_an_ordinary_vendor_is_not_a_recruiter(self, jd):
        assert choose(jd=jd).mode == am.REVIEW

    @pytest.mark.parametrize("part", ["-", "- ", "position type: ", "position type -", "contract ", "our client ", "one of our ",
                                      "the client, ", "1 to ", "hiring ", "automated ", "do not ", "AI to ", "applications by ", "\n"])
    def test_a_strange_posting_cannot_hold_the_board_up(self, part):
        """One row of dashes used to take 37 seconds."""
        text, start = (part * 30_000)[:30_000], time.monotonic()
        am.ask_first("Acme", text[:3000], text)
        am.bars_agents(text)
        assert time.monotonic() - start < 3

    def test_one_sentence_without_an_end_is_read_quickly(self):
        """It took 6 seconds: every W2 read the whole of it again."""
        text, start = ("on w2 " * 5000)[:29_990] + " full-time", time.monotonic()
        am.ask_first("Acme", "Developer", text)
        assert time.monotonic() - start < 1


class TestReview:
    def test_a_site_seen_to_have_a_plain_form_and_no_ban(self):
        assert choose(PLAIN).mode == am.REVIEW


class TestTheTable:
    def test_a_ban_is_quoted_with_where_it_was_read(self):
        for system in am.SYSTEMS:
            assert system.mode in am.MODES and re.fullmatch(r"\d{4}-\d\d-\d\d", system.seen)
            if "ban" in system.why or system.mode != am.PACKET:
                assert system.terms.startswith("https://"), system.name
            if "ban" in system.why:
                assert system.quote, system.name

    def test_no_host_is_listed_twice(self):
        hosts = [h for s in am.SYSTEMS for h in s.hosts]
        assert len(hosts) == len(set(hosts))


class TestAgentLink:
    """Where an agent may be sent instead of the job board a role was found on."""
    JOB = role_select.ApplyJob("1", "Acme", "Analyst", "https://www.linkedin.com/jobs/view/4100000001", 4.5)

    def link(self, tmp_path, url="https://careers.acme.example/7", *, status=CONFIRMED, jd=JD, company="Acme"):
        job = dataclasses.replace(self.JOB, company=company)
        kit_files.save_jd(tmp_path, job.url, job.role, jd)
        employer_posting._save(tmp_path, job, Posting(status, url=url, checked="2026-12-01T00:00:00+00:00"))
        return am.agent_link(tmp_path, job, ("Example Bank",))

    @pytest.mark.parametrize("url", ["https://careers.acme.example/7", PLAIN, "https://acme.wd1.myworkdayjobs.com/x/job/1"])
    def test_the_employers_own_posting(self, tmp_path, url):
        """A login is no reason not to: the agent sees it, stops and hands the role back."""
        assert self.link(tmp_path, url) == url

    @pytest.mark.parametrize("url", ["https://job-boards.greenhouse.io/acme/jobs/1", "https://jobs.ashbyhq.com/acme/1",
                                     "https://jobs.lever.co/acme/1", "https://acme.breezy.hr/p/1",
                                     "https://careers.acme.example/open?gh_jid=77", "https://acme.example/jobs?ashby_jid=a-1"])
    def test_not_where_the_form_checks_for_bots(self, tmp_path, url):
        """Usually out of sight, so the agent can't be trusted to stop at it."""
        assert self.link(tmp_path, url) == ""

    def test_not_where_the_posting_turns_software_away(self, tmp_path):
        assert self.link(tmp_path, jd=f"{JD} We do not accept applications submitted by bots.") == ""

    @pytest.mark.parametrize("status", [UNSURE, CLOSED, NOT_LISTED, NOT_FOUND])
    def test_only_when_it_is_certainly_the_same_job(self, tmp_path, status):
        assert self.link(tmp_path, status=status) == ""

    def test_never_looked_up(self, tmp_path):
        assert am.agent_link(tmp_path, self.JOB) == ""

    @pytest.mark.parametrize("url", ["https://www.careers-page.com/acme/job/1", "https://www.linkedin.com/jobs/view/1",
                                     "https://www.indeed.com/viewjob?jk=1"])
    def test_not_where_the_terms_ban_it(self, tmp_path, url):
        assert self.link(tmp_path, url) == ""

    @pytest.mark.parametrize("jd,company", [
        ("Our client, a leading bank, is hiring.", "Acme"), (JD, "Acme Staffing"),
        ("You will work on site at Example Bank.", "Acme"), ("This is a 12 month contract.", "Acme"), ("", "Acme")])
    def test_not_where_the_person_should_ask_first(self, tmp_path, jd, company):
        assert self.link(tmp_path, jd=jd, company=company) == ""


class TestRun:
    def test_names_go_to_the_file_and_never_to_the_log(self, tmp_path, monkeypatch, capsys):
        jobs = [SimpleNamespace(num=str(n), company=c, role="Dev | Lead", score=4.5, url=f"https://x.example/{n}")
                for n, c in enumerate(["Hooli", "Globex", "Initech"], 1)]
        monkeypatch.setattr(role_select, "select", lambda *a, **k: jobs)
        monkeypatch.setattr(search_config, "load_search_config", lambda *a, **k: {})
        monkeypatch.setattr(never_apply, "listed", lambda *a, **k: ())
        monkeypatch.setattr(cover_letters, "jd_for_job",
                            lambda co, base, job, **k: ("Our client is hiring." if job.num == "3" else JD, "jd"))
        monkeypatch.setattr(employer_posting, "find", lambda co, js, areas, force: {
            "1": Posting(CONFIRMED, url=PLAIN), "2": Posting(NOT_FOUND, reason="Not found."), "3": Posting(UNSURE)})
        out = am.run(tmp_path, out_dir=tmp_path / "out")
        log, page = capsys.readouterr().out, out.read_text(encoding="utf-8")
        assert re.findall(r"\] (\w+): (\d)", log) == [("ask", "1"), ("packet", "1"), ("review", "1")]
        for name in ("Hooli", "Globex", "Initech"):
            assert name in page and name not in log
        assert "| 4.5 | Hooli | Dev / Lead |" in page and "zoho.com/recruit/terms.html" in page

    def test_no_roles(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(role_select, "select", lambda *a, **k: [])
        assert am.run(tmp_path) is None and "no open roles" in capsys.readouterr().out
