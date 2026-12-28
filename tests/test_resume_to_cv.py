"""A résumé's way into career-ops/cv.md and on to what the evaluator reads.

setup-profile.mjs used to know six headings, each only in one spelling, and threw
away everything above the first of them: a Word or PDF résumé that opened with
"Work Experience" gave a cv.md with no jobs, exit 0 and no warning, and that cv.md
is what PROFILE.md, every evaluation, letter and résumé, and the cloud read. These
drive the REAL generator, then the PROFILE.md seed and the evaluator's candidate
block built from what it wrote.
"""

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import handoff
from pipeline._batch_common import candidate_profile_for_prompt, eval_system_prompt
from pipeline.app import onboard
from pipeline.resume_text import extract_resume_text
from tests.test_app_onboard import _node_workdir, needs_npm_packages
from tests.test_resume_text import _make_docx, _make_odt

ROOT = Path(__file__).resolve().parent.parent
FORM = {"name": "Pat Example", "email": "pat@example.com", "phone": "+1 (214) 555-0142",
        "location": "Dallas, TX", "target_roles": "Patient Access Representative",
        "locations": "Dallas, TX", "sites": ["indeed"]}
TOP = ["Pat Example", "Dallas, TX 75201 | 214-555-0142 | pat@example.com"]
NO_JOBS = "No work experience heading was found in your résumé."


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """`setup(lines)` runs the generator on a résumé and bootstraps the handoff
    folder, as a Save does: cv.md, PROFILE.md, the evaluator's candidate block and
    the generator's warnings."""
    work = _node_workdir(tmp_path)
    co, out = work / "career-ops", tmp_path / "handoff"
    monkeypatch.setenv("HANDOFF_OUT_DIR", str(out))

    def run(resume, markdown="", **form):
        text = resume if isinstance(resume, str) else "\n".join(resume)
        result = onboard.run_generation(work, onboard.build_onboarding_json({**FORM, **form}, text, markdown))
        handoff.bootstrap_handoff_dir(out, career_ops=co)
        return SimpleNamespace(
            cv=(co / "cv.md").read_text(encoding="utf-8"),
            master=(out / "PROFILE.md").read_text(encoding="utf-8"),
            block=candidate_profile_for_prompt(co), prompt=eval_system_prompt(co),
            profile=(co / "config" / "profile.yml").read_text(encoding="utf-8"),
            warnings=result.get("warnings"), work=work)
    return run


def _in_a_terminal(work: Path, lines: list[str]) -> str:
    """What `node setup-profile.mjs --auto` prints for a résumé in `work`."""
    shutil.copy(work / "config" / "search.example.yml", work / "config" / "search.yml")
    (work / "resume.txt").write_text("\n".join(lines), encoding="utf-8")
    r = subprocess.run(
        ["node", str(ROOT / "setup-profile.mjs"), "--auto", "--force", "--resume", "resume.txt"],
        cwd=work, capture_output=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _sections(cv: str) -> dict[str, list[str]]:
    """cv.md as {heading: its non-empty lines}, the first part under ""."""
    parts = re.split(r"(?m)^## (.+)$", cv)
    out = {"": parts[0].split("\n")}
    for title, body in zip(parts[1::2], parts[2::2]):
        out.setdefault(title, []).extend(body.split("\n"))
    return {title: [ln for ln in body if ln.strip()] for title, body in out.items()}


# Each layout as (the résumé's heading, the heading cv.md files it under, lines).
# None as the heading is text above the first one.
LAYOUTS = {
    "front desk, work first": [
        ("WORK EXPERIENCE", "Professional Experience",
         ["Birch Clinic, Patient Access Representative, 2021 to 2025", "• Registered 60 patients a day"]),
        ("EDUCATION", "Education", ["Dallas College, Associate of Arts, 2019"]),
        ("SKILLS", "Skills", ["Epic, scheduling, insurance verification"]),
        ("CERTIFICATIONS", "CERTIFICATIONS", ["CHAA, 2022"])],
    "nurse, licences first": [
        ("Licenses & Certifications", "Licenses & Certifications", ["RN, Texas Board of Nursing", "BLS and ACLS"]),
        ("Education and Training", "Education and Training", ["Texas Woman's University, BSN"]),
        ("Clinical Experience", "Clinical Experience", ["Med-surg rotation, 180 hours"]),
        ("Professional Experience", "Professional Experience", ["Mercy Hospital, RN, 2020 to 2025"]),
        ("Volunteer Work", "Volunteer Work", ["Free clinic, two Saturdays a month"])],
    "truck driver": [
        ("HIGHLIGHTS OF QUALIFICATIONS", "Professional Summary", ["Clean driving record, 6 years."]),
        ("LICENSES AND ENDORSEMENTS", "LICENSES AND ENDORSEMENTS", ["CDL-A, hazmat, tanker"]),
        ("DRIVING EXPERIENCE", "DRIVING EXPERIENCE", ["Lone Star Freight, OTR Driver, 2019 to 2025"]),
        ("OTHER WORK HISTORY", "OTHER WORK HISTORY", ["Hardware store, Lot Associate, 2016 to 2019"])],
    "warehouse, colons": [
        ("Objective:", "Objective", ["A steady first-shift job close to home."]),
        ("Employment History:", "Professional Experience",
         ["Acme Freight, Forklift Operator, 2018 to 2025", "Loaded 40 trucks a week"]),
        ("Core Competencies:", "Skills", ["Reach truck, pallet jack, RF scanner"]),
        ("Licences:", "Licences", ["Forklift licence, renewed 2024"]),
        ("References:", "References", ["Available on request"])],
    "teacher, lower case": [
        ("about me", "Professional Summary", ["Second grade teacher who runs a calm room."]),
        ("teaching experience", "teaching experience", ["Oak Elementary, 2015 to 2025"]),
        ("work history", "Professional Experience", ["YMCA, Camp Counselor, 2012 to 2015"]),
        ("honors & awards", "honors & awards", ["Teacher of the Year, 2022"]),
        ("languages", "languages", ["English and Spanish"])],
    "text above the headings, and one nobody expected": [
        (None, "About", ["Bilingual dental assistant", "patexample.com", "Seven years chairside."]),
        ("Work Experience", "Professional Experience", ["Smile Dental, Lead Assistant, 2019 to 2025"]),
        ("Things I Am Proud Of", None, ["Trained nine new assistants"]),
        ("Technical Skills", "Skills", ["Dentrix, digital x-rays"]),
        ("Soft Skills", "Soft Skills", ["Calming nervous patients"])],
    "the same heading on page two": [
        ("Experience", "Professional Experience", ["Acme, Clerk, 2020 to 2025"]),
        ("EXPERIENCE", "EXPERIENCE", ["Globex, Cashier, 2016 to 2020"]),
        ("Education & Certifications", "Education & Certifications", ["GED, 2015", "Food handler card"])],
    "career changer, contact details under a heading": [
        ("CONTACT", "CONTACT", ["Cell 214-555-0142"]),
        ("EDUCATION", "Education", ["GED, 2015"]),
        ("RETAIL EXPERIENCE", "RETAIL EXPERIENCE", ["Corner Market, Cashier, 2019 to 2025"]),
        ("OTHER EXPERIENCE", "OTHER EXPERIENCE", ["Lawn care, 2015 to 2019"])],
    "letterspaced": [
        ("P R O F I L E", "Professional Summary", ["Patient line cook."]),
        ("W O R K E X P E R I E N C E", "Professional Experience", ["Corner Diner, Line Cook, 2017 to 2025"]),
        ("E D U C A T I O N", "Education", ["El Centro, Culinary Arts"])],
}


def _lines(layout) -> list[str]:
    return TOP + [ln for heading, _, body in layout for ln in ([heading] if heading else []) + body]


def _assert_everything_arrives(layout, got):
    sections = _sections(got.cv)
    filed = [title for _, title, _ in layout if title]
    assert list(sections)[1:] == list(dict.fromkeys(filed))       # the résumé's own order
    under = ""
    for heading, title, body in layout:
        under = title or under
        for line in body + ([heading] if not title else []):
            assert line in sections[under], line
            assert line in got.master, line
            assert line in got.block and line in got.prompt, line
    assert got.warnings == []


@needs_npm_packages
class TestEveryLineArrives:
    @pytest.mark.parametrize("name", LAYOUTS)
    def test_from_text(self, setup, name):
        _assert_everything_arrives(LAYOUTS[name], setup(_lines(LAYOUTS[name])))

    @pytest.mark.parametrize("name", ["front desk, work first", "nurse, licences first"])
    def test_from_docx_and_odt(self, setup, tmp_path, name):
        lines = _lines(LAYOUTS[name])
        docx = _make_docx(tmp_path / "r.docx", lines)
        odt = _make_odt(tmp_path / "r.odt", [("p", ln) for ln in lines])
        for path in (docx, odt):
            _assert_everything_arrives(LAYOUTS[name], setup(extract_resume_text(path)))

    def test_from_pdf(self, setup, tmp_path):
        from pipeline.resume_tailor import find_soffice, render_pdf
        if find_soffice() is None:
            pytest.skip("LibreOffice (soffice) not installed")
        layout = LAYOUTS["warehouse, colons"]
        pdf = render_pdf(_make_docx(tmp_path / "r.docx", _lines(layout)), tmp_path / "pdf")
        _assert_everything_arrives(layout, setup(extract_resume_text(pdf)))

    def test_jobs_laid_out_in_a_docx_table_stay_under_their_heading(self, setup, tmp_path):
        from docx import Document
        doc = Document()
        for line in [*TOP, "Work Experience"]:
            doc.add_paragraph(line)
        row = doc.add_table(rows=1, cols=2).rows[0]
        row.cells[0].text, row.cells[1].text = "2021 to 2025", "Birch Clinic, Receptionist"
        doc.add_paragraph("Education")
        doc.add_paragraph("Dallas College")
        doc.save(str(tmp_path / "r.docx"))
        got = setup(extract_resume_text(tmp_path / "r.docx"))
        sections = _sections(got.cv)
        assert sections["Professional Experience"] == ["2021 to 2025", "Birch Clinic, Receptionist"]
        assert sections["Education"] == ["Dallas College"]

    def test_a_resume_with_no_headings_is_kept_whole(self, setup):
        body = ["Birch Clinic, Receptionist, 2021 to 2025", "Answered 90 calls a day", "CHAA, 2022"]
        got = setup(TOP + body)
        assert _sections(got.cv)["About"] == body
        assert all(line in got.block for line in body)

    def test_the_name_and_contact_lines_are_not_repeated(self, setup):
        got = setup(["Résumé", "PAT EXAMPLE", "Phone: (214) 555-0142 • Email: pat@example.com",
                     "Dallas, TX 75201", "Work Experience", "Acme"])
        assert "About" not in _sections(got.cv)
        # A credential beside the name, and a detail the form does not hold, stay.
        got = setup(["Pat Example, RN, BSN", "linkedin.com/in/pat | pat@example.com",
                     "Work Experience", "Acme"])
        assert _sections(got.cv)["About"] == ["Pat Example, RN, BSN", "linkedin.com/in/pat | pat@example.com"]

    def test_the_headline_comes_from_a_summary_under_any_of_its_names(self, setup):
        got = setup([*TOP, "Career Profile", "Calm front desk lead with 6 years in clinics.",
                     "Work Experience", "Acme"])
        assert "headline: Calm front desk lead with 6 years in clinics." in got.profile
        # An objective says what the person wants, not who they are.
        got = setup([*TOP, "Objective", "To obtain a front desk position.", "Work Experience", "Acme"])
        assert "headline: Patient Access Representative candidate" in got.profile


@needs_npm_packages
class TestABodyLineIsNoHeading:
    @pytest.mark.parametrize("line", [
        "Education Coordinator", "• Skills:", "- Projects", "Skills:", "Experience in triage",
        "Key Achievements", "Training", "Volunteer", "Skills: Epic, Excel", "experience",
        "Director, Patient Experience", "Certifications tracked for 40 staff"])
    def test_inside_a_job(self, setup, line):
        job = ["Birch Clinic", line, "Registered 60 patients a day"]
        got = setup([*TOP, "WORK EXPERIENCE", *job, "EDUCATION", "Dallas College"])
        assert _sections(got.cv)["Professional Experience"] == job
        assert _sections(got.cv)["Education"] == ["Dallas College"]
        inventory = got.master.split("## Skills inventory")[1].split("## Standing answers")[0]
        assert "Registered 60 patients" not in inventory

    def test_labels_inside_the_skills(self, setup):
        skills = ["Languages:", "Spanish, English", "Software:", "Epic"]
        got = setup([*TOP, "Skills", *skills, "Work Experience", "Acme"])
        assert _sections(got.cv)["Skills"] == skills

    @pytest.mark.parametrize("work, skills", [("WORK EXPERIENCE:", "SKILLS:"), ("WORK EXPERIENCE", "SKILLS:"),
                                              ("Work Experience", "SKILLS:")])
    def test_a_label_in_a_job_is_told_from_a_heading_in_capitals(self, setup, work, skills):
        got = setup([*TOP, work, "Acme, 2018 to 2025", "Skills:", "Phones", "Globex, 2015 to 2018", skills, "Epic"])
        assert _sections(got.cv)["Professional Experience"] == [
            "Acme, 2018 to 2025", "Skills:", "Phones", "Globex, 2015 to 2018"]
        assert _sections(got.cv)["Skills"] == ["Epic"]

    def test_a_word_that_only_looks_like_a_heading_is_not_dropped(self, setup):
        got = setup([*TOP, "Work Experience", "Acme", "Interests", "Volunteering", "Languages"])
        assert "## Interests" in got.cv and "## Volunteering" in got.cv and "## Languages" in got.cv


# A line that gives away a date of birth, an age or a marital status, with what is
# left of it. setup-profile.mjs takes these out of a PDF, Word or ODT résumé and
# pipeline/handoff.py out of a Markdown one, with a copy of the patterns each, so
# both are held to these lists. This one holds wherever the line stands.
LEFT_OUT = [
    ("Date of Birth: March 12, 1961", ""), ("DATE OF BIRTH - 12 MARCH 1961", ""), ("Date of birth 12/03/1961", ""),
    ("DOB 03/12/1961", ""), ("D.O.B.: 12th of March, 1961", ""), ("DOB: 12-Mar-61.", ""), ("DOB: 12 / 3 / 1961", ""),
    ("DOB: 1961, March 12", ""), ("DOB: 12 mars 1961", ""), ("DOB: 3/12", ""), ("Birth date: 1961-03-12", ""),
    ("Birthdate: Mar 12 1961", ""), ("Birthday: March 12", ""), ("Year of birth: 1961", ""), ("Birth: 12 March 1961", ""),
    ("Date-of-Birth: 12/03/1961", ""), ("D/O/B: 12/03/1961", ""), ("Date of Birth ....... 12/03/1961", ""),
    ("Date of Birth (dd/mm/yyyy): 12/03/1961", ""), ("Date and place of birth: Lyon, 12 March 1961", ""),
    ("Date of Birth & Age: 12/03/1961, 64 years", ""), ("Date of Birth/Age: 12-03-1961 / 64", ""),
    ("Date  of\u00a0birth:\t12 March 1961", ""), ("Date of birth | 12 March 1961", ""),
    ("Born: 12 March 1961 in Lyon", ""),
    ("Marital status: Married", ""), ("MARITAL STATUS SINGLE", ""), ("Martial status - divorced", ""),
    ("Marital status: domestic partnership", ""), ("Marital status: Married since 1985", ""),
    ("Marital status: Single, never married", ""),
    ("Civil status: Widowed", ""), ("Family status: Married with 2 children", ""),
    # On a line that says other things too.
    ("Plano, TX | DOB: 03/12/1961 | Married", "Plano, TX"),
    ("Plano, TX | DOB: March 12, 1961 | Single | Notary public", "Plano, TX | Notary public"),
    ("Single | DOB: 03/12/1961 | Plano, TX", "Plano, TX"), ("Gender: Female | Single | Plano, TX", "Plano, TX"),
    ("Plano, TX | DOB: 03/12/1961 – Married", "Plano, TX"),
    ("Plano, TX DOB: 03/12/1961", "Plano, TX"), ("Plano, TX\tDOB:\t03/12/1961", "Plano, TX"),
    ("Pat Example (DOB: 03/12/1961), RN", "Pat Example, RN"), ("Pat Example (DOB 03/12/1961)", "Pat Example"),
    ("DOB: March 12, 1961, Registered Nurse, CDL-A", "Registered Nurse, CDL-A"),
    ("DOB: 03/12/1961 (64 years old), Married, 2 children, Registered Nurse", "Registered Nurse"),
    ("Plano, TX, Married, DOB: 03/12/1961", "Plano, TX"),
    ("Nationality: Canadian, Date of Birth: 12 March 1961, Marital Status: Single, Phone: 555-0142",
     "Nationality: Canadian, Phone: 555-0142"),
    ("Date of Birth: 12 March 1961 Marital Status: Married Nationality: Canadian", "Nationality: Canadian"),
    ("Nationality: Canadian DOB: 03/12/1961 Address: 12 Oak Street", "Nationality: Canadian Address: 12 Oak Street"),
    ("Marital status: Domestic partnership, open to relocation, CDL-A", "open to relocation, CDL-A"),
    ("Marital status: Civil partnership Phone: 555-0142", "Phone: 555-0142"),
    ("DOB: 03/12/1961 Age: 64 Sex: F", ""), ("DOB: 03/12/1961 Registered Nurse", "Registered Nurse"),
    # Markdown's bold and bullets.
    ("**Date of Birth:** March 12, 1961", ""), ("- **Marital status:** Married", ""), ("**DOB** 03/12/1961", ""),
    ("Plano, TX | **DOB:** 03/12/1961 | **Married**", "Plano, TX"),
]
# With no label, or an unusual answer: only above the headings and under a personal one.
LEFT_OUT_OF_PERSONAL_DETAILS = [
    ("Born 12 March 1961", ""), ("Born in 1961, married, two children", ""),
    ("Born 12.03.1961 in Lyon, Canadian citizen", "Canadian citizen"),
    ("Age: 64", ""), ("Age 64, married", ""), ("64 years old", ""),
    ("Married", ""), ("Married, two children", ""), ("Married. Two children.", ""), ("Single, no children", ""),
    ("Married, 2 children, Canadian citizen", "Canadian citizen"),
    ("64 years old, single, Canadian", "Canadian"), ("Canadian, 64 years old, married", "Canadian"),
    ("Plano, TX | Age 64 | Notary public", "Plano, TX | Notary public"),
    ("Marital status: In a relationship", ""), ("Status: Single", ""), ("Sex/Civil status: Female/Single", ""),
]
# Work, or something else about the person, in the same words.
KEPT = [
    "Verified date of birth, insurance and address at check-in", "Entered DOB and SSN into Epic",
    "Date of birth, insurance and address checked for every patient", "DOB: checked at every visit",
    "Checked DOB, 2 identifiers for 60 patients a day", "Sorted charts by date of birth 1940 to 1960", "Date of birth",
    "Birth certificates processed", "Labor and delivery / birth center", "Birthday parties for 20 children",
    "Born-digital records", "Born and raised in Plano, TX", "Born in 2015, the program serves 400 families",
    "Cared for twins, born March 2019", "Place of birth: Lyon", "Nationality: Canadian",
    "Ages 2 to 5", "Age groups: toddlers", "Age: 2-5 years", "Age 65 and over", "Average age: 64",
    "Taught children, 5 years old", "Aged 30 days receivables", "64 years",
    "Single point of contact", "Single", "Single | Double | Triple endorsements", "Single, twin and queen beds made",
    "Married filing jointly returns", "Married name changes: 40 a week",
    "Prepared returns for single, married, and joint filers",
    "Marital status, dependents and income reviewed for 40 applicants", "Updated marital status: single to married",
    "Marital status changes processed in HRIS", "Recorded marital status (single, married, divorced)",
    "Recorded marital status: single, married, divorced",
    "Family status, housing and income interviews", "Separated 40 patient files a day", "Two children",
    "Mercy Hospital, RN, 03/2019 to 12/2025",
    # The Department of Buildings, in New York.
    "Permit Expediter, NYC DOB | March 2005 – August 2009", "Plan Examiner, NYC DOB\t06/2015 - 08/2019",
    "NYC DOB 03/2012 - 05/2015, Permit Clerk", "Office Aide, NYC DOB 2003 | Brooklyn, NY",
    "Plan Examiner | DOB | 03/2005 - 12/2009", "Site Safety Training card, NYC DOB 05/2023",
    # "Label: what I did."
    "Marital status: processed 900 changes a year in Workday",
    "Marital status: updated for 900 employees, new hires onboarded, I-9s checked",
    "Family status: reviewed under Fair Housing rules for 200 applications",
    "DOB: 99.8% match rate on 500 charts a day", "DOB: checked 24/7 at the ER front desk",
    "DOB: matched for 1200 patients a week", "Date of birth: 100% two-identifier compliance, 2019 to 2022",
    "Birthday: planned 40 parties a month in 2019, trained 6 hosts", "Status: Active Top Secret clearance",
    "Civil status: married, single, and widowed records indexed at the registry",
    "Intake fields: name | marital status | children | income | rent",
    "Found duplicate charts (same DOB 01/01/1900) and merged 300",
    "Fixed 300 charts with the placeholder date of birth 01/01/1900 in Epic",
]
# In a job these are the end of a line the PDF wrapped, or a list of clients.
KEPT_IN_A_JOB = [line for line, _ in LEFT_OUT_OF_PERSONAL_DETAILS] + [
    "Gave medication reminders to a woman with dementia who was", "87 years old",
    "Led evening groups for people who were newly separated, engaged,", "married and divorced",
    "Counseled clients on benefits after a change to", "marital status: married, divorced, widowed",
    "Private client • 92 years old • hospice", "Filing statuses handled: Single | Married | Head of Household",
    "A/R follow-up | Aged 30 | Aged 60 | Aged 90 | Denials", "Age: 18, 24 and 36 month rooms",
    "Status: single, double and triple shifts covered",
]


@needs_npm_packages
class TestSelfIdentificationStaysOut:
    """Text above the first heading used to be thrown away, self-identification
    answers with it. Keeping that text must not put them in career-ops (#227) or
    in front of the model that scores the person (#165). A date of birth, an age
    and a marital status are left out with them."""

    ANSWERS = ("Female", "Hispanic", "not a protected veteran", "she/her", "I have a disability")

    def test_answers_are_left_out_and_said(self, setup):
        got = setup(["Pat Example (she/her)", "Gender: Female | patexample.com",
                     "Race/Ethnicity: Hispanic or Latino, Nationality: Canadian",
                     "Veteran Status: I am not a protected veteran", "Work Experience",
                     "EEO Specialist, City of Dallas", "Served 2,000 veterans",
                     "Personal Information", "Disability status: Yes, I have a disability",
                     "Clean driving record"])
        for answer in self.ANSWERS:
            assert answer not in got.cv and answer not in got.master and answer not in got.prompt, answer
        for kept in ("patexample.com", "Nationality: Canadian", "EEO Specialist, City of Dallas",
                     "Served 2,000 veterans", "Clean driving record"):
            assert kept in got.cv and kept in got.prompt, kept
        (warning,) = got.warnings
        assert warning.startswith("Left out of your CV") and '"Gender: Female"' in warning

    def test_answers_do_not_reach_the_derived_headline(self, setup):
        """The headline and exit story are the summary's first sentence, and
        profile.yml is in every prompt."""
        got = setup([*TOP, "Summary", "Disability: None", "Calm nurse (she/her) with 6 years in clinics.",
                     "Work Experience", "Acme"])
        assert "headline: Calm nurse with 6 years in clinics." in got.profile
        assert "she/her" not in got.prompt and "Disability" not in got.cv

    @pytest.mark.parametrize("end", ["\r\n", "\r", "\v", "\x85"])
    def test_an_answer_ends_with_its_line_whatever_ends_it(self, setup, end):
        got = setup(end.join(["Pat Example", "Gender: Female", "DOB: March 12, 1961", "Married", "Work Experience",
                              "Acme, 2020", "Served clients"]))
        assert _sections(got.cv)["Professional Experience"] == ["Acme, 2020", "Served clients"]
        assert not re.search("Female|1961|Married", got.cv) and len(got.warnings) == 1

    def test_a_birth_date_and_a_marital_status_above_the_headings(self, setup):
        got = setup(["Pat Example", "Plano, TX | Date of Birth: March 12, 1961 | Married", "Age: 64",
                     "Bilingual dental assistant", "Work Experience", "Acme"])
        assert _sections(got.cv)["About"] == ["Plano, TX", "Bilingual dental assistant"]
        for text in (got.cv, got.master, got.prompt, got.profile):
            assert not re.search(r"1961|March 12|Married|Age: 64", text)
        (warning,) = got.warnings
        assert '"Date of Birth: March 12, 1961", "Married", "Age: 64"' in warning
        assert "not about your own gender, race, veteran status, disability, pronouns, date of birth, age or " \
            "marital status, reword it" in warning

    @pytest.mark.parametrize("first", ["Pat Example (she/her)", "Pat Example (DOB: 03/12/1961)",
                                       "Pat Example, born 12 March 1961"])
    def test_an_answer_beside_the_name_is_not_kept_as_the_name(self, setup, tmp_path, first):
        """The résumé's first line is the name the wizard's form opens with, and the
        command line takes it as it stands."""
        lines = [first, *TOP[1:], "Work Experience", "Acme"]
        got = setup(lines, name=onboard.parse_resume_info("\n".join(lines))["name"])
        assert got.cv.startswith("# Pat Example\n") and "full_name: Pat Example\n" in got.profile
        assert not re.search("she/her|1961|## About", got.cv + got.prompt)
        assert "Left out of your CV" in got.warnings[0]
        assert "Left out of your CV" in _in_a_terminal(got.work, lines)
        co = got.work / "career-ops"
        assert (co / "cv.md").read_text(encoding="utf-8").startswith("# Pat Example\n")
        assert "full_name: Pat Example\n" in (co / "config" / "profile.yml").read_text(encoding="utf-8")

    @staticmethod
    def _through(setup, route, lines):
        """What is left of `lines` in cv.md, in a job or under a personal heading, or
        for Markdown in the fact bank."""
        if route == "job":
            return _sections(setup([*TOP, "Work Experience", *lines]).cv)["Professional Experience"]
        if route == "personal":
            return _sections(setup([*TOP, "Work Experience", "Acme", "Personal Details", *lines]).cv)["Personal Details"]
        md = "\n\n".join(["# Pat Example", "Notary public", *lines, "## Experience\n- Acme\n"])
        got = setup("Pat Example", markdown=md)
        assert got.cv == md                      # copied as written, answers and all
        bank = got.master.split("Notary public\n", 1)[1].split("## Experience")[0]
        return [line for line in bank.split("\n") if line.strip()]

    @pytest.mark.parametrize("route", ["job", "personal", "markdown"])
    def test_a_birth_date_an_age_and_a_marital_status_are_left_out(self, setup, route):
        lines = LEFT_OUT + (LEFT_OUT_OF_PERSONAL_DETAILS if route != "job" else [])
        got = self._through(setup, route, [line for line, _ in lines])
        assert got == [rest for _, rest in lines if rest]

    @pytest.mark.parametrize("route, bullet", [("job", ""), ("job", "• "), ("personal", ""),
                                               ("markdown", ""), ("markdown", "- ")])
    def test_work_that_names_one_is_kept(self, setup, route, bullet):
        lines = [bullet + line for line in KEPT + (KEPT_IN_A_JOB if route == "job" else [])]
        assert self._through(setup, route, lines) == lines

    def test_a_markdown_section_above_the_jobs_is_not_personal_details(self, setup):
        """The fact bank keeps it, and nothing says what it lost."""
        def bank(heading):
            got = setup("Pat Example", markdown=f"# Pat Example\n\nMarried\n\n## {heading}\n\n- Caregiver for a man\n"
                                                "  87 years old\n\n## Experience\n- Acme\n")
            return got.master
        assert "87 years old" in bank("Volunteer Work") and "Married" not in bank("Volunteer Work")
        assert "87 years old" not in bank("Personal Details")

    def test_a_birth_date_does_not_reach_the_derived_headline(self, setup):
        got = setup([*TOP, "Summary", "DOB: March 12, 1961, Married, two children",
                     "Calm nurse with 6 years in clinics.", "Work Experience", "Acme"])
        assert "headline: Calm nurse with 6 years in clinics." in got.profile
        assert not re.search("1961|Married|two children", got.profile + got.prompt)

    def test_a_label_and_its_answer_in_two_cells_of_a_word_table(self, setup, tmp_path):
        from docx import Document
        doc = Document()
        for line in [*TOP, "Personal Details"]:
            doc.add_paragraph(line)
        rows = [("Date of birth", "12 March 1961"), ("Marital status:", "Single"), ("Age", "64"), ("Gender", "Female"),
                ("Date and place of birth", "12 March 1961, Lyon"), ("Date of birth", "checked at intake")]
        colons = [("Date of Birth", ":", "12 March 1961"), ("Marital Status", ":", "Single"),
                  ("Nationality", ":", "Canadian")]
        for cells in (rows, colons):                    # a cell of its own for the colon is common
            table = doc.add_table(rows=len(cells), cols=len(cells[0]))
            for row, texts in zip(table.rows, cells):
                for cell, text in zip(row.cells, texts):
                    cell.text = text
        doc.save(str(tmp_path / "r.docx"))
        got = setup(extract_resume_text(tmp_path / "r.docx"))
        assert _sections(got.cv)["Personal Details"] == [
            "Lyon", "Date of birth", "checked at intake", "Nationality", ":", "Canadian"]
        md = "# Pat Example\n\n**Date of birth**\n12 March 1961\n\n**Marital status**\n\nMarried\n\n## Experience\n- Acme\n"
        assert not re.search("1961|Married", setup("Pat Example", markdown=md).prompt.split("# Pat Example", 1)[1])

    @pytest.mark.parametrize("route", ["personal", "markdown"])
    def test_a_very_long_line_is_read_in_linear_time(self, setup, route):
        """One pattern that reads a blank run again from each of its spaces takes
        minutes on a line this long, and the wizard's Save stops waiting at two."""
        lines = [f"Plano{unit * (200_000 // len(unit))}, TX" for unit in (" ", "\t", " \t", "_", "a", "DOB: ", "married, ")]
        start = time.monotonic()
        assert len(self._through(setup, route, lines)) == len(lines)
        assert time.monotonic() - start < 30

    def test_a_markdown_resumes_answers_do_not_reach_the_fact_bank(self, setup):
        md = ("# Pat Example\n\nGender: Female\n\nPlano, TX | **Pronouns:** she/her\n\n"
              "<!-- say less\nabout Acme\nDOB: 03/12/1961 -->\n\nNotary public (they/them)\n\n"
              "Served 2,000 veterans\n\n## Experience\n- Acme\n")
        got = setup("Pat Example", markdown=md)
        for gone in ("Female", "she/her", "they/them", "say less", "about Acme"):
            assert gone not in got.master and gone not in got.block, gone
        for kept in ("Plano, TX", "Notary public", "Served 2,000 veterans"):
            assert kept in got.block, kept


@needs_npm_packages
class TestWarnings:
    def test_no_work_heading_is_said(self, setup):
        got = setup([*TOP, "Education", "Dallas College", "Expérience", "Acme, 2020"])
        (warning,) = got.warnings
        assert warning.startswith(NO_JOBS) and '"Work Experience"' in warning
        assert "Acme, 2020" in got.block                # said, and kept all the same
        # A heading with nothing under it holds no jobs either.
        assert setup([*TOP, "Education", "Dallas College", "Work Experience"]).warnings == [warning]

    @pytest.mark.parametrize("heading", [
        "Work Experience", "PROFESSIONAL EXPERIENCE", "Employment History", "Employment:", "Work History",
        "Career History", "Professional Work Experience", "W O R K   E X P E R I E N C E", "Relevant Experience", "Experience & Projects", "## Experience", "EXPERIENCE _____",
        "Military Service", "Internships"])
    def test_a_work_heading_is_found_however_it_is_written(self, setup, heading):
        assert setup([*TOP, heading, "Acme, 2020 to 2025"]).warnings == []

    def test_a_heading_with_a_joined_letter_is_still_one(self, setup):
        got = setup([*TOP, "Pro\uFB01le", "Calm.", "Work Experience", "Acme", "Certi\uFB01cations", "CHAA"])
        assert _sections(got.cv)["Professional Summary"] == ["Calm."]
        assert _sections(got.cv)["Professional Experience"] == ["Acme"]

    def test_a_resume_with_no_text_is_not_said_to_be_kept(self, setup):
        """What a scanned PDF gives the command line; the wizard refuses it."""
        (warning,) = setup("\n\n").warnings
        assert warning.startswith("No text could be read from your résumé")

    def test_a_markdown_resume_is_copied_and_warns_of_nothing(self, setup):
        md = "# Pat Example\n\n## Where I have worked\n- Acme\n"
        got = setup("Pat Example\nWhere I have worked\nAcme", markdown=md)
        assert got.cv == md and got.warnings == []

    def test_a_line_the_cv_lost_is_named(self, setup, tmp_path, monkeypatch):
        """The check is on generateCV, not a step of it: a copy of the script
        that drops a section, as the old one did, says what is missing."""
        script = (ROOT / "setup-profile.mjs").read_text(encoding="utf-8")
        loop = "for (const { kind, plain, title, body } of sections) {\n"
        assert script.count(loop) == 1
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "setup-profile.mjs").write_text(
            script.replace(loop, loop + "    if (kind === 'other') continue;\n"), encoding="utf-8")
        try:
            os.symlink(ROOT / "node_modules", broken / "node_modules", target_is_directory=True)
        except OSError:
            pytest.skip("symlinks need a privilege this machine lacks")
        monkeypatch.setattr(onboard, "_SCRIPT", broken / "setup-profile.mjs")
        (warning,) = setup([*TOP, "Work Experience", "Acme", "Certifications", "CHAA, 2022", "BLS"]).warnings
        assert warning.startswith('2 lines of your résumé did not reach your CV, starting with "CHAA, 2022".')

    @pytest.mark.parametrize("heading, said", [("Things I did", True), ("Work Experience", False)])
    def test_the_command_line_says_it_last(self, setup, tmp_path, heading, said):
        work = setup(TOP).work
        out = _in_a_terminal(work, [*TOP, heading, "Acme, 2020"])
        assert "Acme, 2020" in (work / "career-ops" / "cv.md").read_text(encoding="utf-8")
        assert (NO_JOBS in out) is said
        if said:
            assert NO_JOBS in out.strip().splitlines()[-1]


def test_both_sides_know_the_same_names_for_a_skills_section():
    """setup-profile.mjs renames the section in the cv.md it writes;
    pipeline/handoff.py finds it in a Markdown résumé's, which is a copy."""
    script = (ROOT / "setup-profile.mjs").read_text(encoding="utf-8")
    (titles,) = re.findall(r"^  \['skills', true, '(.*)'\],$", script, re.MULTILINE)
    assert handoff._SKILLS_TITLES == titles
