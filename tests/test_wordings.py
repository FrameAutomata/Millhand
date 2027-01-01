"""Which of a form's questions the usual answers settle (pipeline/wordings.py). The sentences
were read on 280 real forms, with a made-up employer in place of each; the near misses were
written to break the matcher. A question that is asked is never wrong, so every table of what
is answered is short of one that isn't."""
from __future__ import annotations

import re
import time

import pytest

from pipeline import wordings as w

YES_NO = ["Yes", "No"]
CV = "Pat Doe. Dallas, TX. Support engineer at Initech: billing in Python and Go. Hooli, contract: internal tools. BSc 2016."
PAY = "$90,000 to $110,000 a year"
STREET = "12 Elm Street, Dallas, TX 75201"
REMOTE_US = "Remote (United States)"


def person(city="Dallas", state="TX", country="United States", zone="Central", work=w.ANY, move="no", **more):
    home = w.home_of({"street": "12 Elm Street", "city": city, "state": state, "zip": "75201", "country": country, "zone": zone})
    return {"home": home, "work": work, "move": move, "before": {"cv": CV, "also": ""}, "start": 2, "adult": True, "privacy": True,
            "now": {"employer": "Initech", "title": "Support Engineer", "still": True, "notice": 3},
            "pay": {"text": PAY, "country": home["code"]}, "bound": w.SOME, "family": "Vandelay Industries", "check": "check",
            "record": True, "texts": True, **more}


PEOPLE = {
    "dallas": person(), "later": person(work=w.LATER), "needs": person(work=w.NEEDS), "mover": person(move="yes"),
    "toronto": person("Toronto", "Ontario", "Canada", "Eastern"), "manchester": person("Manchester", "England", "United Kingdom", ""),
    "buffalo": person("Buffalo", "NY", zone="Eastern"), "atlanta": person("Atlanta", "Georgia", zone="Eastern"),
    "berlin": person("Berlin", "", "Germany", ""), "san juan": person("San Juan", "", "Puerto Rico", ""),
    "belfast": person("Belfast", "Northern Ireland", "United Kingdom", ""), "lebanon": person("Lebanon", "TN"),
    "jersey city": person("Jersey City", "NJ", zone="Eastern"), "seattle": person("Seattle", "WA", zone="Pacific"),
    "bengaluru": person("Bengaluru", "Karnataka", "India", "", move="yes"),
}


def ask(who, label, options=(), hint="", place=REMOTE_US, company="Globex", asks_about=(), kind=""):
    """What is answered to it: the choice or the text, "" when it is asked."""
    facts = PEOPLE[who] if isinstance(who, str) else who
    item = {"label": label, "hint": hint, "kind": kind or ("choice" if options else "text"), "options": list(options), "required": True}
    got = w.match(item, facts, {"company": company, "place": place, "asks_about": set(asks_about)})
    assert not got or got.answer and not got.why or got.why and not got.answer
    assert not (got and got.answer and options) or got.answer in options
    return got.answer if got else ""


def lines(text):
    return [part.strip() for line in text.strip().splitlines() for part in line.split(" | ")]


def rows(text):
    """(what is before the first bar, each part after it) of every line."""
    split = [[part.strip() for part in line.split("| ")] for line in text.strip().splitlines()]
    return [(first, part) for first, *rest in split for part in rest]


# ── working there: Dallas for any employer, with a sponsor later, with one now ──

WORK = rows("""
    YY- | Are you legally authorized to work in the United States? | Are your authorized to work in the USA?
    YY- | Are you authorised to work in the US? | ARE YOU LEGALLY AUTHORIZED TO WORK IN THE UNITED STATES?
    YY- | Are you currently eligible to work in the United States? | Are you legally allowed to work in the United States?
    YY- | Are you legally permitted to work in the U.S.?* | Are you legally work authorized to work in the US?
    YY- | Do you have permission to work in the US? | Do you have the legal right to work in the United States?
    YY- | Can you legally work in the United States? | Are you authorized to work in the country for which you applied?
    YY- | Are you legally authorized to work in the country in which you are applying for a position?
    YY- | Are you legally authorized to work in the country where you are applying?
    YY- | Are you legally authorized to work in the country where the job is located?
    YY- | Are you legally authorized to work in the country where this position is located?
    YY- | Are you authorized to work in the stated location of this role?
    YY- | Are you currently legally authorized to work in the country in which this job is based (e.g. you are a citizen, you have a visa, etc.)?
    YY- | Are you legally authorized to work in the country you reside?
    Y-- | Are you authorized to work in the United States without restrictions?
    Y-- | Are you legally authorized to work in the United States for our Company?
    Y-- | Are you authorized to work lawfully in the United States for Globex?
    Y-- | Are you currently eligible to work in the country where this position is located for any employer?
    YY- | Are you currently eligible to work in the country to which you are applying?
    Y-- | Are you currently eligible to work in the country to which you are applying? If so, you will be asked to provide documentation.
    YY- | Are you currently eligible to work in the country(s) where the job is posted? | Are you legally authorized to work within the United States?
    YY- | Are you legally authorised to work in the country this role is advertised in? | Do you hold the applicable right to work in the country where the role is located?
    YY- | Are you authorized to work lawfully in the location posted for this position? | Do you currently have legal US work authorization?
    YY- | Do you currently have legal work authorization for the country of the position you are applying for?
    YY- | Are you currently eligible to work in your country of residence?
    Y-- | Are you authorized to work in the U.S. on a full-time basis for any employer? | Are you authorized to work for any employer in the United States?
    Y-- | Are you currently authorized to work on a full-time, unrestricted basis for any employer in the country where this position is located?
    Y-- | Are you legally authorized to work for any employer in the United States without any restrictions?
    Y-- | Are you authorized to lawfully work for Globex in the country to which you are applying?
    Y-- | Are you now authorized to work for Globex in the country where this position is located?
    NYY | Will you ever require visa sponsorship from Globex? | Will you now or in the future require visa sponsorship for employment at Globex?
    N-- | Would you require sponsorship to work at Globex now or in the future? If so, which one? If not, please type no.
    NYY | At this time, Globex is unable to provide employment sponsorship. Will you now, or in the future, require Globex to provide employment sponsorship for the country in which you are applying? (for example, H-1B, or other employment-based visa)
    NYY | Will you now or in the future require sponsorship for an immigration-related employment benefit, such as H-1B, E-3, TN, etc.?
    NYY | Will you now or in the future require Globex to commence an immigration case in order to employ you?
    NYY | Do you currently need, or will you require in the future, Globex to sponsor or support a work authorization visa for you to work in the country where this role is based?
    NYY | Will you now or in the future require any Visa sponsorship or Visa transfer to continue working in the country where this role is located?
    NYY | Do you now or in the future require immigration support or visa sponsorship to continue working in the United States?
    NYY | Will you now or in the future require our company to sponsor your employment visa? | Do you now, or will you, require sponsorship in the future to work in the US?
    NYY | Will you now or in the future require sponsorship to maintain that work authorization (e.g., H-1B status)? Note: Responding “Yes” to this question will not preclude you from consideration for employment.
    NYY | Will you now or in the future require sponsorship for work authorization? (This information will not be used in assessing your qualifications for any position.)
    NYY | Do you now or will you in the future require sponsorship to work in the United States? (e.g. H-1B, H-1B1, TN, E-3, F-1 CPT, F-1 OPT/STEM OPT, H-4, J-2, or other visa type)*
    N-Y | Do you now, or will you, require sponsorship to work in the US? | Will you require immigration sponsorship to work in the primary office location for this position?
    YNN | Do you have the right to work in the United States without needing visa sponsorship, now or in the future? Please note we are unable to offer sponsorship for this role.
    YNN | Can you work in the United States without requiring sponsorship now or in the future?
    Y-N | Are you legally authorized to work in the United States (without sponsorship)?
    Y-N | Are you able to work in the US without company sponsorship?
    Y-N | Are you eligible to work in the United States without the need for visa sponsorship?
    NYY | Do you now or in the future require sponsorship? | Do you now, or will you in the future, require Visa sponsorship?
    NYY | Will you ever require visa sponsorship? | Will you require sponsorship for employment visa status now or in the future?
    NYY | Will you now or in the future require sponsorship for employment visa status (e.g., H-1B, TN, E-3, O-1)?
    NYY | Will you now or in the future require any type of sponsorship for employment visa status (e.g. H1-B status)?)
    NYY | Will you now or in the future require employer sponsorship for employment authorization?
    NYY | Will you now or in the future require sponsorship for work authorization?
    NYY | Will you now (or in the future) require visa sponsorship in order to work in the US?
    NYY | Will you, at any point, require employer sponsorship to work in the United States?
    NYY | Will you now, or in the future, require sponsorship (i.e. H-1B visa, etc.) to legally work in the US?
    NYY | Will you now or at any point in the future require visa sponsorship to work in the country for which you are applying?
    NYY | Do you now or will you in the future need sponsorship for employment visa status in the country in which you are applying?
    NYY | Do you now, or will you in the future, require sponsorship for employment visa status (e.g., H-1B visa status, etc.) to work legally in the United States?
    NYY | Do you now, or will you in the future, require immigration sponsorship to work at Globex?
    NYY | Do you now, or will you ever, require employment sponsorship to work in the country where this job is located?
    NYY | Do you now or in the future require visa sponsorship to continue working in the country where this position is located?
    NYY | Will you require immigration sponsorship at any point in the future to maintain authorization to work in the United States?
    NYY | Will you now or in the future require company sponsorship to retain or extend your work authorization in the country where the job is located?
    NYY | Will you now or in the future require employer sponsorship or other employer assistance to obtain, extend, or maintain authorization to work in the country in which you are applying for a position?
    NYY | Will you now or will you in the future require employment visa sponsorship to work in the country in which the job you're applying for is located?
    NYY | Do you now, or will you in the future, require sponsorship for employment authorization in order to legally work in the location associated with this job posting?
    NYY | Will you now or in the future require Globex to commence (“sponsor”) an immigration case in order to employ you?
    NYY | Will you now or in the future require Globex to commence ("sponsor") an immigration case in order to employ you (for example, H-1B or other employment-based immigration case)? This is sometimes called "sponsorship" for an employment-based visa status.
    N-Y | Do you require visa sponsorship? | Do you currently require sponsorship?
    N-Y | Do you require immigration sponsorship to work for Globex in the United States?
    N-Y | Do you now, or will you within the next 18 months, require visa sponsorship to work in the United States?
    N-Y | Will you require Globex's sponsorship to continue or extend your work authorization status?
    N-- | Will you require visa sponsorship either now or in the near future? If yes, please provide details.
    N-- | Will you now or in the future require sponsorship for a visa to remain in your current location?
""")


@pytest.mark.parametrize("want, label", WORK)
def test_whether_they_may_work_there(want, label):
    got = [ask(who, label, YES_NO) for who in ("dallas", "later", "needs")]
    assert got == [{"Y": "Yes", "N": "No", "-": ""}[c] for c in want]


ANYONE = "I am authorized to work for any employer in the country in which this position is based."
NEVER = "No, I do not and will not require immigration sponsorship to legally work in the country where the job is located."
PLACED = [                   # who, the question, the job's place, what is answered
    ("dallas", "Are you legally authorized to work in Canada?", REMOTE_US, ""),
    ("dallas", "Do you require sponsorship?", "Toronto, ON", ""),
    ("dallas", "Do you require sponsorship?", "London", ""),
    ("dallas", "Do you require sponsorship?", "Georgia", ""),
    ("dallas", "Do you require sponsorship?", "Remote (CA, DE)", ""),
    ("dallas", "Do you require sponsorship?", "", ""),
    ("dallas", "Are you authorized to work in the country where this job is located?", "IN, CA, DE", ""),
    ("dallas", "Are you authorized to work in the country where this job is located?", "Austin, TX", "Yes"),
    ("toronto", "Are you legally entitled to work in Canada?", "Toronto, ON", "Yes"),
    ("toronto", "Are you authorized to work in the country where this job is located?", "Toronto, ON", "Yes"),
    ("toronto", "Are you authorized to work in the country where this job is located?", "Ontario, CA", ""),
    ("toronto", "Are you authorized to work in the US?", REMOTE_US, ""),
    ("manchester", "Do you have the right to work in the UK?", "London, UK", "Yes"),
    ("manchester", "Do you require visa sponsorship?", "Leeds, UK", "No"),
    ("manchester", "Do you have the right to work in Northern Ireland?", "Belfast, UK", ""),
    ("berlin", "Are you authorized to work in the country where this role is based?", "Paris, France", ""),
    ("berlin", "Are you authorized to work in the EU?", "Berlin, Germany", ""),
    ("toronto", "Do you live in Ontario?", REMOTE_US, "Yes"),
    ("toronto", "Do you live in the US or Canada?", REMOTE_US, "Yes"),
    ("toronto", "Do you live in the United States?", REMOTE_US, "No"),
    ("toronto", "Do you reside in the country you are applying in?", REMOTE_US, "No"),
    ("manchester", "Are you located in either the United Kingdom OR Poland?", REMOTE_US, "Yes"),
    ("atlanta", "Do you live in Georgia?", REMOTE_US, ""),
    ("buffalo", "Do you live in New York?", REMOTE_US, ""),
    ("san juan", "Do you live in the United States?", REMOTE_US, ""),
    ("later", "Are you a resident of the United States?", REMOTE_US, ""),
    ("mover", "Are you willing to relocate?", "Denver, CO", "Yes"),
    ("mover", "Are you willing to relocate?", "Austin, TX", ""),
    ("mover", "Are you willing to relocate?", "London, UK", ""),
    ("mover", "Are you willing to relocate?", "", ""),
    ("dallas", "Are you willing to relocate?", "Dallas, TX", ""),
    ("dallas", "Are you willing to relocate?", "Springfield", ""),
    ("dallas", "Do you require sponsorship?", "New York, NY; London", "No"),          # open in both, and they'd work in theirs
    ("toronto", "Do you require sponsorship?", "New York, NY; Toronto, ON", "No"),
    ("dallas", "Do you require sponsorship?", "Hybrid- Salem, OR", "No"),
    ("dallas", "Do you require sponsorship?", "US-CA-Campbell-254", "No"),
    ("dallas", "Do you require sponsorship?", "3 Main Way, Riverside, CA 92508", ""),
    ("dallas", "Do you require sponsorship?", "Riverside, CA 92508", "No"),
    ("dallas", "Do you require sponsorship?", "Chicago", "No"),
    ("dallas", "Do you require sponsorship?", "Birmingham", ""),
    ("dallas", "Do you require sponsorship?", "US, CA", ""),              # two countries, or California
    ("dallas", "Do you require sponsorship?", "US, IN", ""),
    ("dallas", "Do you require sponsorship?", "Remote OR Hybrid", ""),    # not Oregon
    ("dallas", "Do you require sponsorship?", "ON SITE, US", "No"),       # nor Ontario
    ("dallas", "Do you require sponsorship?", "Portland, OR", "No"),
    ("dallas", "Do you require sponsorship?", "Smallville, US", "No"),
    ("dallas", "Do you live in the country where this job is located?", "Smallville, IN", ""),       # a town we don't know, so whose
    ("dallas", "Do you live in the country where this job is located?", "Smallville, HR", ""),       # letters are they?
    ("dallas", "Do you live in the country where this job is located?", "Puerto Rico", ""),
    ("san juan", "Do you live in the country where this job is located?", REMOTE_US, ""),
    ("dallas", "Are you willing to relocate?", "Smallville, US", ""),     # they may live near it
    ("mover", "Are you willing to relocate?", "Smallville, US", ""),
    ("dallas", "Are you willing to relocate?", "Smallville, Ohio, US", "No"),
    ("jersey city", "Are you willing to relocate?", "New York, NY", ""),        # over a state line, and near
    ("jersey city", "Are you willing to relocate?", "Boston, MA", "No"),
    ("seattle", "Do you live in Washington?", "Washington, DC", ""),            # the state, or the city
    ("seattle", "Do you live in Washington?", "Seattle, WA", ""),
    ("seattle", "Do you live in Oregon?", "Portland, OR", "No"),
    ("bengaluru", "Are you willing to relocate?", "Bangalore, India", ""),      # one town, two names
    ("bengaluru", "Are you willing to relocate?", "Mumbai, India", "Yes"),
    ("belfast", "Do you live in the United Kingdom?", REMOTE_US, "Yes"),
    ("belfast", "Do you live in Great Britain?", REMOTE_US, ""),
    ("lebanon", "Do you live in Lebanon?", REMOTE_US, ""),                # the one in Tennessee
    ("lebanon", "Do you live in the United States?", REMOTE_US, "Yes"),
]


@pytest.mark.parametrize("who, label, place, want", PLACED)
def test_who_they_are_and_where_the_job_is(who, label, place, want):
    assert ask(who, label, YES_NO, place=place) == want


def test_a_country_the_form_asks_about_stands_in_for_no_place_and_for_nothing_else():
    label = "Do you now or in the future require sponsorship?"
    assert ask("dallas", label, YES_NO, place="Remote", asks_about={"US"}) == "No"
    assert ask("dallas", label, YES_NO, place="Remote", asks_about={"US", "CA"}) == ""
    assert ask("dallas", label, YES_NO, place="Bengaluru", asks_about={"US"}) == ""
    assert w.asks_about([{"label": "Are you authorized to work in the US?"}, {"label": "Do you require sponsorship to work in Canada?"},
                         {"label": "Have you been to France?"}]) == {"US", "CA"}


# ── everything else, for the person in Dallas ────────────────────────────────

SAID = rows(f"""
    Yes | Are you at least 18 years of age? | At the time of application, are you 18+ years of age? | Do you live in Texas?
    Yes | Do you live in Texas or Oklahoma? | Do you live in the UK or the US? | Are you located in the US or Canada?
    Yes | Are you currently located in the US? | Do you reside within the United States? | Are you a resident of the United States?
    Yes | Do you reside in the country you are applying in?
    Yes | This role is open to candidates located in Canada or the US. Are you currently living in, and planning to work from, one of these countries?
    Yes | Do you have a physical address in one of the following states: Colorado, California, Texas, New York, Florida, Georgia, Massachusetts, New Jersey, Pennsylvania?
    No  | Do you live in Indiana? | Are you located in Georgia? | Do you live in Ontario? | Do you live in the state of New York?
    No  | Do you live in Mexico? | Do you reside in California, Colorado or New York?
    No  | Are you located in either the United Kingdom OR Poland? | Are you currently based in the United Kingdom?
    No  | Are you physically located in India? | Do you currently live in Portugal? | Are you willing to relocate?
    No  | Are you open to relocation for this role? | Would you be open to relocating? | Have you previously worked at Globex?
    No  | Have you ever worked at Globex before? | Have you previously worked at or consulted for Globex?
    No  | Have you previously been employed by Globex in any capacity?
    No  | Were you previously employed by Globex? If yes, who did you report to?
    No  | Are you currently, or have you previously, worked for Globex?
    No  | Do you currently or have you previously worked for Globex in the past?
    No  | Have you ever worked for Globex before, as an employee or a contractor/consultant?
    No  | Have you ever worked for Globex as an employee, intern or contractor? Note that providing false or misleading information may result in disqualification from the hiring process.
    No  | Are you currently or have you ever worked for Globex in any capacity? This could include, but is not limited to, a full-time employee, intern, apprentice, or contingent worker.
    No  | Have you previously worked for us? | Have you ever worked for our company before? | Are you currently working at Globex?
    No  | Have you worked at Globex within the last 12 months? | Have you worked for Globex at any other time previously?
    No  | Are you now or have you ever been employed by Globex? | Are you currently or have you ever been a Globex Employee?
    No  | I am a former employee of Globex. | I am a currently an employee or contractor of Globex. | Have you been previously employed by Globex?
    No  | Have you previously worked at Globex (employee or contractor)? | Are you a current Globex employee? If yes, please apply via our Internal Job Board.
    No  | Do you have any relatives or domestic partners currently working for Globex? | Do you have a relative who currently works for Globex?
    No  | Do you have any immediate family members currently or previously employed by Globex? | Do you have any relatives employed by us?
    No  | Do you have any family members or relatives currently employed by Globex? If yes, please provide the following information: Name of the family member, Relationship to you, and Department or role (if known)
    No  | Are you subject to a non-compete agreement? | Do you have a non-compete that is currently in effect?
    No  | Are you currently subject to any non-compete or non-solicitation agreement that would impact your ability to work at Globex or prevent you from accepting a job offer from Globex?
    No  | Are you subject to a non-compete or any other agreements that may prohibit or restrict your employment with Globex?
    No  | Are you currently subject to a non-compete agreement or an agreement not to solicit customers with your current or prior employer which may prevent you from performing the job for which you are applying?
    No  | Are you currently subject to any agreement with a former employer/third party (such as a non-solicitation or non-compete agreement) that may potentially limit your ability to perform the duties of the position you are applying for? If yes, you may be asked to provide a copy for review. Please note answering "yes" will not disqualify your application from consideration.
    No  | Are you subject to a non-compete agreement, non-disclosure agreement, confidentiality agreement, or other similar restrictive covenant agreement that could prohibit your being able to perform the duties associated with the position you are applying for?
    No  | Are you currently bound by any agreements with a current or former employer that may restrict your ability to work for Globex or perform the duties of the position for which you are applying? This includes, but is not limited to, non-compete agreements, confidentiality agreements, or any other contractual obligations that could limit your employment activities.
    Yes | I consent to my interview being recorded via Vandelay, Inc. (United States) to assist in our recruiting efforts.
    Yes | Globex may record and transcribe your interviews (using AI note-taking tools) to help our interviewers focus on the conversation and assess candidates fairly. Do you consent to this?
    Yes | By selecting YES, I consent to receive recruiting SMS messages from Globex at the phone number provided above.
    Yes | Can Globex send updates regarding your job application and candidacy via text?
    Yes | Please confirm if you want to receive text messages on application updates and reminders. Opt-out at any time by replying STOP. Msg & data rates may apply.
    Yes | Are you willing to submit to a background check? | At the time of applying, are you 18 years of age or older?
    No  | Are you a current or former Globex employee? | Are you a former employee of Globex?
    Dallas, TX | Where are you currently located? | Please confirm the city AND state you currently reside in:
    Dallas, TX | If located in the US, in what city and state do you reside? | From where do you intend to work?
    Dallas, TX, United States | Where do you currently live? (City, State, Country)
    12 Elm Street | Address Line 1
    {STREET} | Current mailing address | What is your home address?
    Dallas | City
    TX  | State/Province | Which US State or Canadian Province do you reside in?
    TX  | Our team is regionally dispersed. In which state are you primarily located? | In which US state do you currently reside?
    TX  | If applicable, which US state do you reside in? | What US State do you currently reside in?
    TX  | Which state or province do you currently live in?
    75201 | Postal/Zip Code | Zip / postal code | Zip / code postal | What's your postal code?
    75201 | What is the zip code of your primary residence? | Please provide the zip code of your primary residence.
    United States | Which country do you live in? | What country are you based in? | What is your current country of residence?
    United States | Please choose the country in which you are located. | Please select the country where you currently reside.
    United States | Please select your country of residence from the list below. Globex typically requires employees to work and reside in the country of their employment. Certain geographies may also have provincial requirements.
    United States | This role does require someone to work remotely from Spain. What is your current country of residence?
    Central Time | What is your current time zone? | What is the Time Zone you most commonly operate in?
    Initech | Current Company | Current Employer | Most recent employer | Who is your current employer?
    Initech | Who is your current or previous employer? | What is the name of your current or most recent employer?
    Initech | Current Company (or most recent) | Who is your most recent/current employer? | Please list your most recent Employer here.
    Initech | Please provide the name of your current (or most recent) company
    Support Engineer | Current Title | Current Job Title | What is your current or previous job title?
    Support Engineer | What is your current or most recent job title? | What is your current or more recent job title?
    3 weeks | What is your current notice period? | How much notice do you need to give your current employer?
    {PAY} | Desired salary | What salary range are you expecting? | What are your salary expectations for this role?
    {PAY} | What are your compensation expectations? | What are your base salary expectations in USD?
    {PAY} | What is your desired salary/overall compensation package?
    2 weeks after an offer | What is the soonest you would be able to start? | When is the earliest you could start in this role?
    2 weeks after an offer | What’s your availability to start, if offered the role? | When are you looking to start a new position?
    2 weeks after an offer | Preferred Start Date | What’s your ideal start date for this position? | How soon are you available to start working?
    2 weeks after an offer | When can you start? | How soon can you start? | Earliest start date
    2 weeks after an offer | What is your earliest availability to start? | If you were offered a role, how quickly could you start?
""")


@pytest.mark.parametrize("want, label", SAID)
def test_what_a_question_gets(want, label):
    assert ask("dallas", label, YES_NO if want in YES_NO else ()) == want


# ── near misses: asked, whoever it is, with choices or without ───────────────

ASKED = lines("""
    Will you not require sponsorship now or in the future? | I will not require sponsorship now or in the future.
    Do you NOT require sponsorship? | Are you unable to work in the US without sponsorship?
    Are you authorized to work in the U.S. and will you not require sponsorship?
    Are you a U.S. citizen or permanent resident?
    Are you a U.S. person as defined by ITAR? | Are you legally authorized to work in the US or Canada?
    Are you legally authorized to work in the U.S. now and in the future?
    Are you legally authorized to work in the US, and over 18 years old?
    Are you legally authorized to work in the United States or do you need sponsorship?
    Are you legally authorized to work in the United States; if so, do you require sponsorship?
    Are you legally authorized to work in the United States on your own?
    Are you legally authorized to work in the United States (excluding OPT)?
    Are you legally authorized to work in the United States (e.g. citizen or green card holder)?
    Are you legally authorized to work in the United States? Please select no if on a visa.
    Are you legally authorized to work in the U.S.? If no, please explain.
    Are you legally authorized to work in the U.S.? If yes, please specify your status.
    Are you authorized to work in the US? (Yes = I need sponsorship) | Are you authorized to work in the US (green card)?
    Are you authorized to work in the United States (OPT/CPT)?
    Are you authorized to work in the United States for your current employer only?
    Are you authorized to work in the United States with sponsorship? | Are you authorized to work in the US without a visa?
    Are you authorized to work overtime? | Are you legally permitted to work in this role? | Are you eligible to work at Globex?
    Are you eligible to work in the US for this government contract? | Are you eligible for rehire?
    Do you have the right to work from home? | Do you have the right to work in the US without telling your employer?
    Can you work in the United States? | Is your spouse authorized to work in the US? | Will your spouse require visa sponsorship?
    Will you now or in the future require sponsorship? (Answer No if you hold a green card)
    Do you require sponsorship for a security clearance?
    Do you require H-1B sponsorship transfer? | Do you require sponsorship? Note: No means you will need it.
    Do you require sponsorship? If not, what is your status? | Do you require sponsorship? Which visa do you have?
    Do you require sponsorship to work in New Mexico? | Do you currently require, or have you ever required, visa sponsorship?
    Will you require relocation or visa sponsorship? | Do you understand that this role does not offer visa sponsorship?
    What is your current visa status? | Do you live in the US (California or New York)? | Do you live in the US? (excluding California)
    Do you live in the US? We can't hire in Texas. | Do you live in the US but outside of California? | Do you live in the US? (不包括加州)
    Do you live in the US and Canada? | Do you live in a state other than Texas? | Do you live outside the United States?
    Do you live in Paris, Texas? | Do you live in Ontario, California or Nevada? | Do you live in Fort Worth?
    Do you live within 50 miles of Dallas? | Do you live in Texas, or plan to move there?
    Do you live in the United States and are you a citizen?
    Do you have a home address in one of the following locations: United States - California, Colorado, New York?
    This role is open to candidates based in the US (California or Colorado). Are you currently located in one of these states?
    Are you not located in the US? | Are you based in the United States full time? | Are you located in the Central time zone?
    Are you a resident of Texas for tax purposes? | Are you a permanent resident of the United States?
    Which country are you a permanent resident of? | What is your country of residence for tax? | What city would you like to work in?
    City of birth | City where the job is located | Address of your most recent employer | What is your address on file with the DMV?
    Where do you live and how did you hear about us? | Are you willing to relocate to Chicago?
    Are you willing to relocate at your own expense? | Are you unwilling to relocate? | Would you need relocation assistance?
    Have you never worked at Globex? | Have you ever worked with Globex products? | Have you ever applied to Globex before?
    Have you ever interviewed or worked at Globex? | Have you ever worked for or been a customer of Globex?
    Have you previously worked at Globex or any of its subsidiaries? | Have you previously worked at Globex Europe?
    Have you previously worked at Globex (formerly Vandelay)? | Have you previously worked at Vandelay?
    Have you worked for a company of Globex? | Have you worked for a former employee of Globex? | Have you worked with us before?
    Have you been employed by Globex or any company that Globex has acquired? | Have you worked for Globex or another employer in this field?
    Have you worked for a competitor of Globex? | Have you been terminated by Globex? | Has anyone in your family worked for Globex?
    Do you know anyone who has worked at Globex? | Do you currently work with a vendor employed by Globex?
    What is your current salary? | What is your expected hourly rate? | What are your salary expectations in EUR?
    What are your salary expectations (€)? | What are your monthly salary expectations?
    What are your compensation expectations? Please enter a number only. | Are you comfortable with the salary range for this position?
    What is your notice period in days? | Can you start on January 15? | When did you start your current job?
    When would you be available to work weekends? | When can you start an interview process? | Earliest start date (MM/DD/YYYY)
    What is the earliest you could start, and what is your notice period? | Are you <18 years of age? | Are you under 18 years of age?
    Are you at least 21 years of age? | Are you over 18 and able to lift 50 pounds?
    Do you require a visa or sponsorship? | Will you require a work permit or sponsorship to work in the US? | Will you require US work authorization?
    Do you require sponsorship for your spouse? | Do you require sponsorship to work in the location you selected?
    Do you require sponsorship to work in the country where you were born? | Do you require sponsorship in the country where you live and work?
    Do you not require sponsorship? | Would you take this job without sponsorship? | Do you require H-1B sponsorship transfers?
    Are you authorized to work in the United States for your current employer only? | Are you authorized to work in the United States on a visa?
    Are you authorized to work in the US or Canada? | Are you authorized to work in the country where you have a visa? | Are you able to work in the US?
    Can you work in the United States without a visa? | Are you authorized to work in the US without a sponsor's approval?
    Are you currently authorized to work for any employer in either the US or Canada? | In what countries do you have the unrestricted right to work?
    Are you subject to any agreements with Globex? | Are you subject to any employment restrictions? | Are you subject to any employment agreement?
    Are you subject to a non-compete that would not limit your ability to work at Globex? | Have you signed a non-compete with your current employer?
    Do you have any agreements with your current employer? | Are you subject to a non-compete, a court order or a visa restriction?
    Are you subject to any employment agreements and/or post-employment restrictions with your current employer or a past employer?
    Do you have any relatives or friends who work at Globex? | Do you have a relative who works with Globex?
    Do you have any family members employed by Globex's auditors? | Do you have any relatives who work at Globex or its suppliers?
    Do you have a close personal relationship with anyone employed by Globex? | Do you have any relatives who are government officials?
    Do you consent to this? | I consent to my interview being recorded via Zoom to train our models. | I consent to my interview being recorded and shared.
    I consent to receive recruiting and marketing SMS messages from Globex at the phone number provided above.
    Are you willing to submit to a background check and drug screening? | Are you willing to submit to a credit check?
    What is your current start date? | What is your ideal start time? | When would you like to join us for a call? | Start date
    When are you available to start your interviews? | What is the start date for this role?
    Do you require sponsorship (i.e. H-1B)? | Do you require sponsorship (i.e. a green card)?
    Do you require sponsorship? If yes, what is your spouse's status? | Do you require sponsorship? If yes, please select no.
    Have you previously worked at Globex? If yes, are you eligible for rehire?
    Do you live in Great Britain? | What is your permanent address? | Permanent address
    What is the expected salary? | What is the expected compensation for this role?
""")


@pytest.mark.parametrize("label", ASKED)
def test_one_word_more_and_it_is_asked(label):
    for who in ("dallas", "later", "needs", "mover", "toronto", "manchester"):
        assert ask(who, label, YES_NO) == ask(who, label) == ""


BESIDE = [                      # who, the question, its choices, the help text under it, what is answered
    ("dallas", "Will you now or in the future require visa sponsorship for employment?", YES_NO,
     "If you’ll require this employer to commence, i.e., “sponsor,” an immigration or work permit case in order to employ you, either "
     "now or at some point in the future, then you should answer yes.", "No"),
    ("dallas", "Will you now or in the future require sponsorship?", ["Yes", "No", "Unsure"],
     "If you are unsure, please select ‘Unsure.", "No"),
    ("dallas", "Work Authorization", [ANYONE, "I will require Globex's sponsorship"], "Note: Upon hire, all employees are required to "
     "submit proof of legal right to work, consistent with applicable law. Globex also participates in the E-Verify program.", ANYONE),
    ("dallas", "Please provide the name of your current (or most recent) company", (),
     "Note: if you're currently employed at Globex, please submit your application via our Internal Job Board", "Initech"),
    ("dallas", "From where do you intend to work?", (), "Please list city and state. (ie: San Francisco, CA)", "Dallas, TX"),
    ("dallas", "City", (), "City where you were born", ""),
    ("dallas", "City", (), "Which city are you applying to work in?", ""),
    ("dallas", "State", ["California", "Texas"], "Select the state where you hold your nursing license", ""),
    ("dallas", "Zip code", (), "Zip code of the store you are applying to", ""),
    ("dallas", "Street Address", (), "Your most recent employer's address", ""),
    ("dallas", "Do you live in the United States?", YES_NO, "For at least the past 5 years", ""),
    ("dallas", "Current Title", (), "Mr, Ms, Dr", ""),
    ("dallas", "What is your desired salary?", (), "Hourly rate please", ""),
    ("dallas", "Earliest start date", (), "For the internships that begin on June 1", ""),
    ("dallas", "Are you at least 18 years of age?", YES_NO, "Answer no if you need a work permit", ""),
    ("dallas", "Have you previously worked at Globex?", YES_NO, "Include any company it has bought.", ""),
    ("dallas", "Are you located in the country in which this job is based?", YES_NO,
     "This role does require someone to work remotely from Spain.", ""),
    ("dallas", "City", (), "City, State", ""),
    ("dallas", "Where are you currently located?", (), "City, State", "Dallas, TX"),
    ("mover", "Are you willing to relocate?", YES_NO, "At your own expense", ""),
    ("mover", "Are you willing to relocate? If yes, please list the cities you would consider.", (), "", ""),
]


@pytest.mark.parametrize("who, label, options, hint, want", BESIDE)
def test_help_text_we_have_not_read_sends_it_to_the_person(who, label, options, hint, want):
    assert ask(who, label, options, hint) == want


PICKED = [                      # who, the question, its choices, what is taken
    ("dallas", "Work Authorization", [ANYONE, "I will require Globex's sponsorship", "My status to work there is unknown."], ANYONE),
    ("later", "Work Authorization", [ANYONE, "I will require Globex's sponsorship", "My status to work there is unknown."], ""),
    ("dallas", "Will you require sponsorship?", ["Yes, I will require it now", "Yes, I will require it later", NEVER], NEVER),
    ("dallas", "Will you require sponsorship?", ["Yes", "No", "Not sure"], "No"),
    ("dallas", "Will you require sponsorship?", ["Yes", "No", "N/A"], "No"),
    ("dallas", "Will you require sponsorship?", ["No", "Yes - H-1B transfer", "Yes - new H-1B"], "No"),
    ("dallas", "Will you require sponsorship?", ["Yes", "No", "Prefer to discuss"], ""),
    ("dallas", "Will you require sponsorship?", ["Yes", "No", "No, I have a green card"], ""),
    ("dallas", "Will you require sponsorship?", ["Yes", "No, I am a U.S. citizen"], ""),
    ("dallas", "Will you require sponsorship?", ["Yes, I will not require sponsorship", "No, I will require sponsorship"], ""),
    ("needs", "Will you now or in the future require sponsorship?", ["Yes", "No", "I need an H-1B transfer"], ""),
    ("later", "Will you now or in the future require sponsorship?", ["Yes, now", "Yes, in the future", "No"], ""),
    ("later", "Will you now or in the future require sponsorship?", ["Yes, I will require sponsorship now", "No"], ""),
    ("dallas", "Are you authorized to work in the US?", ["YES", "NO"], "YES"),
    ("dallas", "Are you authorized to work in the US?", ["Yes, for any employer", "Yes, for my current employer only", "No"], ""),
    ("dallas", "Are you authorized to work in the US?", ["Yes, with sponsorship", "Yes, without sponsorship", "No"], ""),
    ("dallas", "Are you authorized to work in the US?", ["I am", "I am not"], ""),
    ("dallas", "Are you authorized to work in the US?", ["Yes, but I need sponsorship", "No"], ""),
    ("later", "Are you authorized to work in the US?", ["Yes", "No", "I will require sponsorship"], ""),
    ("later", "Are you authorized to work in the US?", ["Yes", "Yes, but will need sponsorship later", "No"], ""),
    ("later", "Are you authorized to work in the US?", ["Yes", "No", "I have a visa (H-1B, OPT, TN)"], ""),
    ("dallas", "State", ["Ohio", "Texas", "Utah"], "Texas"),
    ("dallas", "Which state do you live in?", ["OH", "TX"], "TX"),
    ("dallas", "Which state do you live in?", ["(CA) Ontario", "(US) Texas"], "(US) Texas"),
    ("dallas", "Which state do you live in?", ["Texas (Dallas)", "Texas (other)"], ""),
    ("dallas", "Which state do you live in?", ["California", "Other"], ""),
    ("dallas", "What country are you based in?", ["Canada", "USA", "Other"], "USA"),
    ("dallas", "What country do you live in?", ["United States - California", "United States - Other", "Canada"], ""),
    ("dallas", "What is your current time zone?", ["Eastern Time (ET)", "Central Time (CT)", "Pacific Time (PT)"], "Central Time (CT)"),
    ("dallas", "What timezone do you live in?", ["MST", "EST", "PST", "CST"], "CST"),
    ("dallas", "What is your current time zone?", ["Eastern US", "Western US", "Central Europe", "Asia"], ""),
    ("dallas", "What time zone are you in?", ["PST/PDT", "Central European Time (CET)", "India (IST)"], ""),
    ("buffalo", "What is your time zone?", ["US Pacific", "Eastern European", "Other"], ""),
    ("dallas", "Are you located in or willing to relocate to the country for which you are applying?",
     ["Yes, I live in the country for which I am applying.", "No, but I am willing to relocate."],
     "Yes, I live in the country for which I am applying."),
    ("mover", "Are you based in New York?", ["Yes", "No", "I am willing to relocate"], ""),
    ("dallas", "Have you previously been employed at Globex for any length of time?",
     ["I have not previously been employed at Globex", "I have been employed at Globex as an intern"],
     "I have not previously been employed at Globex"),
    ("dallas", "Have you ever worked for Globex?", ["Yes - Previous Contractor", "Yes - Previous Intern", "No"], "No"),
    ("dallas", "Have you ever worked for Globex?", ["I have never worked at Globex", "I currently work at Globex in a contractor role"],
     "I have never worked at Globex"),
    ("dallas", "Have you ever worked for Globex?", ["No, but I have applied", "No", "Yes"], ""),
    ("dallas", "Have you ever worked for Globex?", ["No", "Yes", "Through a staffing agency"], ""),
    ("dallas", "How quickly could you start?", ["Immediately", "1-2 Weeks", "3-4 Weeks"], "1-2 Weeks"),
    ("dallas", "When can you start?", ["Within 2 weeks", "Within 1 month"], ""),
    ("dallas", "When can you start?", ["January 2027", "Summer 2027"], ""),
    ("dallas", "What is your notice period?", ["2 weeks", "3 weeks", "4+ weeks"], "3 weeks"),
    ("dallas", "What are your salary expectations?", ["Under $100k", "Over $100k"], ""),
    ("mover", "Are you willing to relocate?", ["Yes, at my own expense", "Yes, with assistance", "No"], ""),
    # a choice about another country than the question's
    ("dallas", "Are you authorized to work in the US?", ["Yes, I am authorized to work in Canada", "No"], ""),
    ("dallas", "Are you authorized to work in the US?", ["Yes, I am authorized to work in the United States", "No"],
     "Yes, I am authorized to work in the United States"),
    ("dallas", "Will you require sponsorship?", ["Yes", "No, I do not require sponsorship to work in Canada"], ""),
    ("dallas", "Work Authorization", ["I am authorized to work in Canada for any employer", "I will require sponsorship"], ""),
    # someone who needs it later doesn't need it today
    ("later", "Will you now or in the future require sponsorship?", ["Yes, I do require sponsorship", "No"], ""),
    ("later", "Will you now or in the future require sponsorship?", ["Yes, I will require sponsorship", "No"], "Yes, I will require sponsorship"),
    # a yes that is about more than them and this employer
    ("dallas", "Have you ever worked for Globex?", ["Yes, I have worked at Hooli, a Globex company", "No"], ""),
    ("dallas", "Have you ever worked for Globex?", ["Yes, or a family member has", "No"], ""),
    ("dallas", "Have you ever worked for Globex?", ["Yes, as an employee of a contractor", "No"], ""),
    ("dallas", "Have you ever worked for Globex?", ["Yes", "No", "I have worked for a vendor of Globex"], ""),
    ("dallas", "Have you ever worked for Globex?", ["Yes, I worked for Globex as an intern", "I currently work at Globex", "No"], "No"),
    ("dallas", "What is your current time zone?", ["Central America", "Eastern Time", "Pacific Time"], ""),
    ("dallas", "State", ["Texas", "Texas " + "and so on " * 90], ""),      # nobody could read that one in a list
]


@pytest.mark.parametrize("who, label, options, want", PICKED)
def test_a_choice_must_say_that_and_no_more(who, label, options, want):
    assert ask(who, label, options) == want


def test_what_only_some_countries_have():
    assert [ask(who, "State/Province") for who in ("toronto", "manchester", "berlin")] == ["Ontario", "", ""]
    assert [ask(who, "In which US state do you currently reside?") for who in ("toronto", "manchester")] == ["", ""]
    assert ask("manchester", "What is your current time zone?") == ask("mover", "From where do you intend to work?") == ""
    assert ask("berlin", "Which country do you live in?", ["Germany", "France", "Other"]) == "Germany"


def test_pay_is_said_only_for_a_job_in_their_own_country():
    places = {REMOTE_US: PAY, "Remote": PAY, "": PAY, "Berlin, Germany": "", "London": "", "New York, NY; Toronto, ON": PAY,
              "Berlin, Germany; Toronto, ON": ""}
    assert {p: ask("dallas", "What are your salary expectations?", place=p) for p in places} == places
    assert ask("toronto", "What are your base salary expectations in USD?", place="Toronto, ON") == ""


GROSS = "Please provide your annual gross salary expectation (in local currency and numerical format without special characters)"


US_NOW, NEEDS_ONE = {"bound": w.FREE}, {"bound": w.FREE, "work": w.NEEDS}
OVER = lines("""
    Do you currently live in the location where this role is based? | Are you located in the office location for this role?
    Are you currently located in or willing to relocate to this location?
    Do you require a visa and/or sponsorship to work in the United States? | Will you require a work permit or visa sponsorship to work in the US?
    Are you authorized to work in the US without a visa or sponsorship? | Can you work in the US without a work permit or visa sponsorship?
    Are you authorized to work in the US without sponsorship, and will you require sponsorship in the future?
    Are you authorized to work in the US without sponsorship or will you need sponsorship?
    Do you require sponsorship or any other support? | Do you require any assistance or sponsorship?
    Do you require sponsorship or a visa to work in the United States? | Do you require sponsorship or a work permit to work in the US?
    Will you now or in the future require sponsorship or work authorization?
    Are you authorized to work in the US without sponsorship or a visa? | Are you authorized to work in the US without sponsorship or work authorization?
    Do you have any other employment or non-compete agreement that would interfere with this job?
    Do you have any current employment or non-compete agreement that would conflict with this position?
    Do you have any other job or non-compete that would conflict with this position?
    Do you have a non-compete agreement, and would you be able to perform the duties of this job?
    Do you have a non-compete agreement, or would you be able to work for us?
    Have you worked for Globex before, and are you currently employed? | Have you ever been employed by Globex, or are you currently a contractor?
    What is your preferred position when you start?
    Are you currently employed, or have you ever worked at Globex? | Have you worked for Globex or any other agency?
    Have you ever worked in retail or for Globex? | Have you ever worked for a Globex contractor?
    Do you have a non-compete, and are you currently employed? | Do you have a non-compete, or are you able to work for Globex?
    Do you have any current or past non-compete agreements? | Do you have any previous non-compete agreements?
    Are you subject to any agreements or restrictions that may limit your ability to work at Globex?
    Do you have any non-compete or other restrictions that would prevent you from working for us?
    What role are you looking to start? | When were you hired to start this job? | How soon can you start looking for a new job?
""")


@pytest.mark.parametrize("label", OVER)
def test_words_we_know_in_an_order_that_asks_something_else(label):
    """Every word of these is in some list. Nobody said that much, whatever they said."""
    for more in ({}, US_NOW, NEEDS_ONE, {"work": w.LATER}):
        assert ask(person(**more), label, YES_NO) == ask(person(**more), label) == ""


MORE_THAN_SAID = [               # who, the question, its choices, the help text under it
    ({}, "Do you currently live in the country where this job is based?", ["Yes, I live in the location where this role is based", "No"], ""),
    *(({"work": w.LATER}, f"Are you legally authorized to work for {whom} in the United States?", YES_NO, "")
      for whom in ("any company", "this employer", "an employer", "a company", "our company")),
    ({"work": w.LATER}, "Are you authorized to work in the United States?", ["Yes, I am authorized to work in the US for any company", "No"], ""),
    *(({"work": status}, label, YES_NO, "") for status in (w.LATER, w.NEEDS) for label in (
        "Will you now or in the future require H-1B visa sponsorship?", "Will you now or in the future require employment-based green card sponsorship?")),
    ({"work": w.NEEDS}, "Do you require TN visa sponsorship?", YES_NO, ""),
    ({"work": w.NEEDS}, "Do you require sponsorship?", ["Yes, I will require H-1B sponsorship", "No"], ""),
    *(({}, label, YES_NO, hint) for label, hint in (       # theirs is a confidentiality agreement
        ("Do you have a non-compete or any agreement with a former employer?", ""),
        ("Do you have any non-compete agreements, or agreements with a previous employer?", ""),
        ("Do you have a non-compete that would restrict your employment with Globex or any non-disclosure agreement with a current employer?", ""),
        ("Are you subject to a non-compete agreement?", "This includes confidentiality agreements."),
        ("Are you subject to a non-compete agreement? This includes confidentiality agreements.", ""),
        ("Are you subject to any agreements that may restrict your ability to work at Globex?", "This includes confidentiality agreements."))),
    ({}, "Have you ever worked at Globex?", YES_NO,
     "If yes, please apply via our internal job board, and if you worked for a subsidiary of ours select Yes too."),
    ({}, "Are you willing to complete pre-employment screening, including a background check?", YES_NO, ""),
    ({}, "I consent to my interview being recorded.", YES_NO, "More information about training AI models on recordings here"),
    *(({"work": status}, "Are you authorized to work in the US without sponsorship?", YES_NO,
       "Mark yes if you will require visa sponsorship now or in the future.") for status in (w.ANY, w.NEEDS)),
    *(({}, label, YES_NO, "If you'll require this employer to commence (i.e. sponsor) an immigration or work permit case in order to employ you, "
       "either now or at some point in the future, then you should answer yes.") for label in (
           "Are you legally authorized to work in the United States?", "Are you authorized to work in the US without sponsorship?")),
    ({}, "Do you require sponsorship?", ["Yes", "No, I do not require sponsorship or a work permit"], ""),
]


@pytest.mark.parametrize("more, label, options, hint", MORE_THAN_SAID)
def test_what_would_say_more_than_they_did_is_asked(more, label, options, hint):
    assert ask(person(**more), label, options, hint) == ""


def test_what_they_did_say_still_answers_the_nearest_to_those():
    for label in ("Will you now or in the future require H-1B visa sponsorship?", "Will you now or in the future require sponsorship (e.g. H-1B)?",
                  "Do you require sponsorship for, or assistance with, an employment visa?"):
        assert ask("dallas", label, YES_NO) == "No"
    assert ask(person(work=w.NEEDS), "Will you now or in the future require sponsorship (e.g. H-1B)?", YES_NO) == "Yes"
    assert ask("dallas", "Are you legally authorized to work for any company in the United States?", YES_NO) == "Yes"
    assert ask("dallas", "Do you currently work for, or have you previously worked for, Globex?", YES_NO) == "No"
    assert ask(person(**US_NOW), "Do you have a non-compete or any agreement with a former employer?", YES_NO) == "No"
    assert ask(person(check="drug"), "Are you willing to complete pre-employment screening, including a background check?", YES_NO) == "Yes"


def test_a_form_that_wants_na_from_somebody_between_jobs():
    left = person(now={"employer": "Initech", "title": "Clerk", "still": False, "notice": None})
    hint = "Please share the name of the current company you are employed by or N/A if currently unemployed"
    assert ask(left, "Most recent employer") == "Initech" and ask(left, "Most recent employer", hint=hint) == ""


def test_a_place_the_job_is_not_in():
    for place in ("Canada; not US", "Remote (not US)", "Remote, outside the US", "Anywhere but US", "Canada (no US)", "Remote (no US)"):
        assert ask("dallas", "Do you require sponsorship?", YES_NO, place=place) == ""


def test_an_employer_named_after_a_place():
    for name, label in (("Canada Foods", "Will you require sponsorship to work in Canada?"), ("Mexico Health", "Do you live in Mexico?"),
                        ("Texas Health", "Have you ever worked in Texas?")):
        assert ask("dallas", label, YES_NO, company=name) == ("No" if "live" in label else "")
    for name, place in (("London Health", "London; New York, NY"), ("Toronto Foods", REMOTE_US)):
        assert ask("dallas", f"Will you require sponsorship to work in {name.split()[0]}?", YES_NO, company=name, place=place) == ""


def test_what_binds_them_says_what_they_can_answer():
    bare, limiting = "Are you subject to a non-compete agreement?", "Are you subject to any agreements that may restrict your ability to work at Globex?"
    broad = "Are you subject to any employment agreements or post-employment restrictions with a past employer?"
    got = {s: [ask(person(bound=s), label, YES_NO) for label in (bare, limiting, broad)] for s in (w.FREE, w.SOME, w.TIED)}
    assert got == {w.FREE: ["No"] * 3, w.SOME: ["No", "No", ""], w.TIED: [""] * 3}
    for label in ("Are you subject to any employment agreement?", "Are you subject to any employment restrictions?",      # a visa's, say
                  "Are you subject to any agreements with Globex that may restrict your ability to work?"):
        assert ask(person(bound=w.FREE), label, YES_NO) == ""


def test_a_relative_there_is_never_denied():
    asks = "Do you have any relatives currently employed by Vandelay?"
    assert ask("dallas", asks, YES_NO, company="Vandelay") == ask("dallas", asks, company="Vandelay, Inc.") == ""
    assert ask(person(family=""), asks, YES_NO, company="Vandelay") == "No"
    assert ask(person(family="my brother is at V&H"), asks.replace("Vandelay", "Vandelay Hooli"), YES_NO, company="Vandelay Hooli") == ""


def test_what_they_allow_is_their_own_yes_or_no():
    drug = "Are you willing and able to complete pre-employment screening, including a background check, drug and alcohol screening, and employment verification?"
    assert ask(person(check="drug"), drug, YES_NO) == "Yes" and ask("dallas", drug, YES_NO) == ""
    for fact, label in (("record", "I consent to my interview being recorded."),
                        ("texts", "By selecting YES, I consent to receive SMS messages from Globex at the phone number provided on my job application.")):
        assert [ask(person(**{fact: said}), label, YES_NO) for said in (True, False)] == ["Yes", "No"]
        assert ask(person(**{fact: True}), label, YES_NO, hint="Recordings may be used to train our models.") == ""


def test_a_form_that_takes_only_a_number_gets_one():
    one, both = (person(pay={"text": PAY, "country": "US", "year": "95000", "open": o}) for o in (False, True))
    for label, hint in ((GROSS, ""), ("Desired salary (numbers only)", ""), ("What are your salary expectations?", "Please enter a number."),
                        ("Expected salary in USD (digits only, no commas)", ""), ("Desired salary (no commas or symbols)", ""),
                        ("Desired salary", "Please enter the amount without currency symbols."), ("Desired salary (amount only)", ""), ("Desired pay (number format)", ""),
                        ("Desired salary", "Numeric value only"), ("Desired base salary", "Please enter the amount per year.")):
        assert ask(one, label, hint=hint) == ask(both, label, hint=hint) == "95000", label
        assert ask("dallas", label, hint=hint) == ask(one, label, hint=hint, place="Berlin, Germany") == "", label      # a range is no number
    for label, hint in (("Desired salary (numbers only, monthly)", ""), ("Desired salary", "Numbers only. We pay weekly."),
                        ("Desired salary (no numbers)", ""), ("Desired salary", "Without numbers"), ("Desired salary currency", ""),
                        ("Desired salary", "Currency"), ("Desired salary format", ""), ("Desired salary (£)", ""), ("Desired salary", "€")):
        assert ask(one, label, hint=hint) == ask(both, label, hint=hint) == "", (label, hint)
    assert ask(one, "Desired salary (in local currency)") == ask(both, "Desired salary (in local currency)") == PAY
    for label, hint in (("What are your base salary expectations in USD?", ""), ("Desired salary ($)", ""), ("Desired salary", "$")):
        assert ask(one, label, hint=hint) == ask(both, label, hint=hint) == PAY
        assert ask(both, label, hint=hint, place="Toronto, ON") == ""
    assert ask(one, "Desired salary (annual)") == PAY


def test_negotiable_wherever_no_amount_is_asked_for():
    said = person(pay={"text": PAY, "country": "US", "year": "95000", "open": True})
    for label in ("Desired salary", "What salary range are you expecting?", "What are your annual salary expectations?", "Desired salary (annual)"):
        assert ask(said, label) == ask(said, label, place="Berlin, Germany") == "Negotiable", label
        assert ask(said, label, hint="Please be specific.") == ask(said, label, hint="“Negotiable” is not an answer.") == "", label
    assert ask(said, "What are your base salary expectations in USD?") == PAY
    assert ask(said, GROSS) == ask(said, "Desired salary", hint="Please enter a number.") == "95000"
    assert ask(said, "What is your current salary?") == ask(said, "Do you accept the listed salary range?", YES_NO) == ""
    choices = ["Under $90,000", "$90,000 or more", "Negotiable"]
    assert ask(said, "Desired salary", choices) == ask(said, "Desired salary in USD", choices) == "Negotiable"
    assert ask(said, "Desired salary", choices[:2]) == ask("dallas", "Desired salary", choices) == ""
    assert ask(said, "Desired salary", [*choices[:2], "Non-negotiable"]) == ""


@pytest.mark.parametrize("year, pay", rows("""
    95000 | $95,000 | 95000 | 95k | $95K a year | USD 95,000 | 95,000 USD per year | $95,000.00 annually | \u20ac95.000 | US$95,000
    95000 | $95,000.60 | \u20ac95.000,50 | 95,000/yr | \u00a395,000 per annum | 95000\u20ac
    2500000 | \u20b925,00,000
          | $90K-110K | $90,000 to $110,000 a year | $45 | $45 an hour | $7,500 a month | 90,000 110,000 | about $95,000 | $95,00 | Negotiable
          | $112.50 | $7,500.50 | $97.50k | 1.5M | 9,5000 | 60,000 net | net 60,000 | OTE $140,000 | 15,000 pcm | max 95000 | 95000 day
          | 1234567890 | 1k | 12,345,67.00
"""))
def test_one_amount_for_a_year(year, pay):
    assert w.a_year(pay) == year


def test_an_hours_pay_is_no_answer_to_a_years():
    for text, want in (("$45 an hour", ""), ("$45 an hour or $90,000 a year", "$45 an hour or $90,000 a year")):
        hourly = person(pay={"text": text, "country": "US"})
        assert ask(hourly, "What are your annual salary expectations?") == ask(hourly, "What is your expected yearly pay?") == want
        assert ask(hourly, "Desired salary (per year)") == ask(hourly, "Desired salary", hint="Annual") == ask(hourly, "Desired pay annually") == want
        assert ask(hourly, "What are your salary expectations?") == text
    hourly["pay"]["year"] = "93600"
    hourly["pay"]["text"] = "$45 an hour"
    assert ask(hourly, "What are your annual salary expectations?") == "93600"


def test_a_job_they_have_left():
    left = person(now={"employer": "Initech", "title": "Support Engineer", "still": False, "notice": 3})
    assert ask(left, "Current Employer") == ask(left, "What is your current notice period?") == ""
    assert ask(left, "Who is your current or most recent employer?") == "Initech"
    unsaid = person(now={"employer": "Initech", "title": "", "still": True, "notice": None}, start=0)
    assert ask(unsaid, "Current Title") == ask(unsaid, "Notice period") == ""      # not what `start` says
    assert ask(unsaid, "When can you start?") == "Right away"


def test_a_fact_they_have_not_said_is_named_and_left_empty():
    item = {"label": "Do you require sponsorship?", "hint": "", "kind": "choice", "options": YES_NO, "required": True}
    about = {"company": "Globex", "place": REMOTE_US, "asks_about": set()}
    assert w.match(item, {}, about) == w.Match("work", why="empty")
    assert w.match({**item, "label": "Are you 18 or older?"}, {}, about) == w.Match("adult", why="empty")
    assert w.match({**item, "label": "Why Globex?", "kind": "long", "options": None}, PEOPLE["dallas"], about) is None
    assert ask("dallas", "City", kind="file") == ask("dallas", "State", ["Texas", "Ohio"], kind="choices") == ""


# ── the employers they have worked for ───────────────────────────────────────

CLERK = "Pat Doe. Clerk at Initech since 2016, evenings.\n"


@pytest.mark.parametrize("company, cv", [
    ("Globex", "Clerk, GLOBEX, 2019"), ("Globex, Inc.", "Clerk at Globex"), ("Acme Robotics", "Clerk at Acme"),
    ("GlobexCorp", "Clerk at Globex Corp"), ("Glo-Bex", "Clerk at Globex"), ("Globex", "Clerk at Glo Bex"), ("Globex's", "Clerk, Globexs"),
    ("Vandelay & Hooli", "Clerk, V&H"), ("Vandelay and Hooli", "Clerk, VH, 2019"), ("Vandelay Import Export", "Clerk at VIE"),
    ("Bank of Vandelay", "Teller, BofV"), ("GloEx", "Driver, Globex Express"), ("Hööli", "Clerk at Hooli"),
    # its name in small letters, in Markdown, with a bracket in it, broken over a line, spaced out, or with marks nobody sees
    ("Globex", "Clerk at globex"), ("Vandelay Hooli", "- **[Vandelay Hooli](https://jobs.example)**, clerk"),
    ("Vandelay Hooli", "Clerk, Vandelay (Dallas) Hooli"), ("Globex", "Clerk at glo-\nbex"), ("Globex", "Clerk at G L O B E X"),
    ("Globex", "Clerk at Glo\u00adbex"), ("Globex", "Clerk at Glo\u200bbex"), ("Globex", "Clerk at \uff27\uff4c\uff4f\uff42\uff45\uff58"),
    # letters no accent comes off, and two ways of writing one sound
    ("Glöbex", "Clerk at Gloebex"), ("Gløbex", "Clerk at Globex"), ("Vandełay", "Clerk at Vandelay"),
    # any form of company after it, on either side
    ("Vandelay Hooli LLP", "Clerk at VH"), ("Vandelay Hooli", "Clerk at VH LLP"), ("VHX S.A.", "Clerk, Vandelay Hooli Xerxes"),
    ("The VHX Group", "Clerk, Vandelay Hooli Xerxes"), ("VHX Technologies", "Clerk, Vandelay Hooli Xerxes"), ("Acme", "Clerk at Acmecorp"),
    # and shorter ways to say it
    ("Vandelay Hooli", "Clerk at VanHo"), ("Vandelay Hooli", "Clerk at Vh"), ("Vandelay", "Clerk at VDLY"),
    ("Vandelay & Norton", "Clerk at V&N"), ("Norton & Vandelay", "Clerk at N&V"), ("Petbnb", "Clerk at Pet BnB"),
    ("Xanadu Vandelay Hooli", "Clerk at X. V. & H."), ("Vandelay Import Export", "Clerk at Vandelay I/E"),
])
def test_worked_there_under_any_spelling_we_can_tell(company, cv):
    label = f"Have you ever worked for {company}?"
    assert ask(person(before={"cv": CLERK + cv, "also": ""}), label, YES_NO, company=company) == ""
    assert ask(person(before={"cv": CLERK, "also": cv}), label, YES_NO, company=company) == ""
    assert ask(person(before={"cv": CLERK, "also": ""}), label, YES_NO, company=company) == "No"


@pytest.mark.parametrize("company, also", [("IGM", "international globex machines"), ("Vandelay Hooli", "v and h"), ("Globex", "globexcorp")])
def test_a_list_of_employers_is_all_names_whatever_its_letters(company, also):
    label = f"Have you ever worked for {company}?"
    assert ask(person(before={"cv": CLERK, "also": also}), label, YES_NO, company=company) == ""
    there = {"employer": also, "title": "Clerk", "still": True, "notice": 2}
    assert ask(person(before={"cv": CLERK, "also": ""}, now=there), label, YES_NO, company=company) == ""


@pytest.mark.parametrize("company", ["VH", "V.H.", "VH Inc.", "株式会社テスト", "Glоbex", "Globex " * 20])
def test_a_name_that_cannot_be_looked_for_is_asked(company):
    """Two letters are short for anything, and another alphabet has its own spellings: the o in that Globex is Cyrillic."""
    assert ask("dallas", f"Have you ever worked for {company}?", YES_NO, company=company) == ""


def test_a_resume_that_says_nothing_or_a_job_there_now_means_asked():
    for cv in (" \n", "# Pat Doe\n\n## Experience\n", "(your name)", CLERK + "x " * 200_000, CLERK + "テスト, 2019"):
        assert ask(person(before={"cv": cv, "also": "Initech"}), "Have you worked for Globex?", YES_NO) == ""
    here = person(now={"employer": "Globex", "title": "Clerk", "still": True, "notice": 2})
    assert ask(here, "Have you worked for Globex?", YES_NO) == ""


def test_words_that_only_look_like_the_name_are_no_job_there():
    """Or every "was at a desk" would be a job at Wasat."""
    cv = CLERK + "I was at a desk, an analyst's partner, and ran REST APIs on AWS with CI/CD for a tier-1 service."
    for company in ("Wasat", "Globex", "Vandelay Import Export", "Hooli Data Systems", "Acme Robotics, LLC"):
        assert ask(person(before={"cv": cv, "also": ""}), f"Have you worked for {company}?", YES_NO, company=company) == "No"


def test_the_employers_name_in_the_question():
    assert ask("dallas", "Have you ever worked at Scale?", YES_NO, company="Scale") == "No"
    assert ask("dallas", "Have you ever worked at scale?", YES_NO, company="Scale") == ""
    assert ask("dallas", "Have you ever worked at a startup?", YES_NO, company="A Startup") == ""
    for company in ("Globex Health", "Globex Motors, Inc.", "Globex (Retail)", "Globex.io", "Globex"):        # as a form shortens it
        assert ask("dallas", "Are you currently employed by Globex?", YES_NO, company=company) == "No"
    assert ask("dallas", "Have you ever worked at Open?", YES_NO, company="Open Labs") == ""
    assert ask("dallas", "Have you ever worked at Globex?", YES_NO, company="Globex Initech") == ""
    assert ask("dallas", "Have you ever worked at vandelay?", YES_NO, company="vandelay") == "No"
    for company in ("Globex LLP", "GLOBEX, INC.", "Globex S.A."):
        assert ask("dallas", "Have you ever worked for Globex?", YES_NO, company=company) == "No"


# ── places ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("place, want", [
    ("Remote (United States)", "US"), ("New York, NY", "US"), ("Vancouver, WA", "US"), ("Los Angeles, CA", "US"), ("US", "US"),
    ("San Francisco, CA; Remote - US", "US"), ("Remote - California", "US"), ("Toronto, Ontario", "CA"), ("Toronto, ON, Canada", "CA"),
    ("New York City", "US"), ("San Francisco Bay Area", "US"), ("Hybrid- Fremont, CA", "US"), ("Birmingham", None), ("San Jose", None),
    ("London, UK", "GB"), ("Berlin, Germany", "DE"), ("Remote", ""), ("", ""), ("Hybrid", ""),
    ("London", None), ("CA", None), ("Georgia", None), ("Ontario, CA", None), ("IN, CA, DE", None), ("Remote (CA, DE)", None),
    ("Toronto; New York, NY", None), ("Canada or US", None), ("Narnia", None), ("EMEA", None),
    ("US, CA, DE", None), ("Smallville, IN", None), ("Smallville, NI", None), ("Smallville, US", "US"), ("Remote OR Hybrid", ""),
])
def test_the_country_a_job_is_in(place, want):
    assert w.country_of({"place": place, "asks_about": set()}) == want
    assert w.country_of({"place": place, "asks_about": {"FR"}}) == ("FR" if want == "" else want)
    assert w.job_is_in(place, "US") is ({"US": True, "": None, None: w.job_is_in(place, "US")}.get(want, False))


# ── the privacy notice ───────────────────────────────────────────────────────

DOC = "Globex Candidate Privacy Policy"
READ_IT = f"I acknowledge that I have read and understood the {DOC}."
STORE = ("By checking this box, I agree to allow Globex to store and process my data for the purpose of considering my eligibility "
         "regarding my current application for employment.")
RECEIPT = "I acknowledge receipt of the Globex Candidate Data Privacy Notice"
PRIVACY = [                     # the question, the help text, the choice
    (STORE, "", STORE),
    ("Please confirm that you have read and agree to Globex's Recruitment Privacy Notice and Privacy Policy.",
     "Recruitment Privacy Notice Privacy Policy", "Acknowledge/Confirm"),
    ('By selecting "I agree," I understand that the information I have provided as part of this job application will be processed in '
     "accordance with Globex's Candidate Privacy Policy.", "Globex's Candidate Privacy Policy", "I agree"),
    (DOC, READ_IT, READ_IT),
    ("Before submitting your application please review the points below:", "Please click here to read the Globex Candidate Data Privacy "
     "Notice. This Privacy Notice is not a contract, express or implied and it does not set terms or conditions of employment.", RECEIPT),
    ("Please review and acknowledge Globex's Candidate Privacy Policy (globex.example/candidate-privacy-notice/).",
     "Candidate Privacy Policy", "Acknowledge/Confirm"),
    ("Do you consent to Globex processing your personal data for the purposes of this application? For additional details, please see "
     "our Applicant Privacy Statement linked below.", "Globex Privacy Notice", "Consent"),
    ('By clicking the "Acknowledge" button, you acknowledge that Globex processes data in accordance with the Globex Applicant Privacy '
     "Policy.", "Globex Applicant Privacy Policy", "Acknowledge"),
    ("Please review the linked document:", f"{DOC} (United States)", READ_IT),
    ("Veuillez consulter le document lié:", f"{DOC} (Canada) Politique de confidentialité des candidats de Globex (Québec)", READ_IT),
    ("Do you consent to Globex processing your personal information for the purpose of assessing your candidacy for this position in "
     "accordance with Globex's Applicant Privacy Policy?", "To read Globex's Applicant Privacy Policy, please click this link here .", "Consent"),
    ("Processing of Personal Data", "When you apply to a job on this site, the personal data contained in your application will be "
     "collected by Globex Inc. and/or one of its subsidiaries (“Globex”) using Greenhouse Software, Inc., a cloud services provider "
     'located in the United States of America ("Greenhouse"). Greenhouse is engaged by Globex to help manage its recruitment and hiring '
     "processes. For more information about how your personal data will be processed by Globex and any rights you may have, please "
     "review Globex's Candidate Privacy Notice at https://globex.example/privacy .", "Acknowledge/Confirm"),
    (f"I acknowledge that I have read and understand the {DOC}.", DOC, "I Acknowledge / I Agree"),
    ("Please review and acknowledge our Candidate Privacy Policy linked below:", "Globex Applicant and Candidate Privacy Policy", READ_IT),
    ("Candidate Privacy Statement (https://globex.example/privacy.pdf)", "When you apply to a job with a Globex group company, information "
     "you submit will be processed by Globex in accordance with our Candidate Privacy Statement .", "I acknowledge the above statement."),
    ("By submitting my application, I acknowledge that I have read and understand Globex's Job Applicant Privacy Notice - "
     "https://globex.example/notice", "", "Acknowledge/Confirm"),
]


@pytest.mark.parametrize("label, hint, choice", PRIVACY)
def test_a_box_about_the_privacy_notice_alone(label, hint, choice):
    assert ask("dallas", label, [choice], hint) == choice
    assert ask("dallas", label, [choice, "No"], hint) == choice
    for more in ("I also agree to arbitration.", "Globex may text me about other roles."):
        assert ask("dallas", label, [choice], f"{hint} {more}") == ask("dallas", f"{label} {more}", [choice], hint) == ""
        assert ask("dallas", label, [f"{choice} {more}"], hint) == ""


NOT_ONLY_PRIVACY = lines("""
    I agree to Globex's Privacy Policy and Terms of Use.
    I have read and understand Globex's Candidate Privacy Policy and AI Guidelines.
    I have read Globex's Privacy Policy and certify that my answers are true.
    I have read Globex's Privacy Policy and agree to receive text messages.
    I have read Globex's Privacy Policy and agree to a background check.
    I consent to the processing of my personal data in accordance with Globex's Privacy Policy and for other roles.
    I agree to allow Globex to store and process my data for the purpose of considering my eligibility for future roles.
    Please confirm receipt of the above linked Global Data Privacy Notice and US Arbitration Agreement.
    I consent to Globex recording my interviews in accordance with its Privacy Policy. | I have not read Globex's Privacy Policy.
    I have read Vandelay's Privacy Policy. | Do you have experience with privacy policy? | Terms & Conditions
    I have read Globex's Privacy Policy https://globex.example/privacy https://globex.example/other.
    I have read Globex's Privacy Policy (https://globex.example/arbitration-agreement).
    I have read Globex's Privacy Policy (https://globex.example/terms-of-use). | I agree to Globex's Privacy Policy https://globex.example/sms-consent
""")


@pytest.mark.parametrize("line", NOT_ONLY_PRIVACY)
def test_a_line_that_asks_for_more_is_theirs(line):
    assert not w.privacy_notice(line, "Globex")
    assert ask("dallas", line, ["I agree"]) == ask("dallas", line, YES_NO) == ask("dallas", DOC, [line]) == ""


def test_a_line_that_only_points_to_the_notice_agrees_to_nothing():
    assert w.privacy_notice(READ_IT, "Globex") and w.privacy_notice(STORE, "Globex")
    assert w.privacy_notice("By applying, you acknowledge that you have read our Privacy Policy.", "Globex")
    assert not w.privacy_notice(DOC, "Globex") and not w.privacy_notice("", "Globex")
    assert ask("dallas", READ_IT) == ask("dallas", DOC, YES_NO) == ask("dallas", READ_IT, ["I agree", "I consent"]) == ""


# ── what a question is about ─────────────────────────────────────────────────

@pytest.mark.parametrize("fact, label", rows("""
    work    | If you require sponsorship, what type of visa do you need?
    work    | What is your work authorization status?
    home    | Are you based within commuting distance of our office?
    home    | Which country and city are you based in?
    move    | Are you willing to relocate to Chicago?
    now     | How long is your notice period, in days?
    pay     | What are your monthly salary expectations?
    start   | What is your earliest possible start date (MM/DD/YYYY)?
    adult   | Are you over 18 and able to lift 50 pounds?
    privacy | I have read the Privacy Policy and agree to arbitration.
            | Describe your experience with visa sponsorship.
            | Do you have experience with relocation software?
            | How do you know when to start refactoring?
            | Tell us about a team you led that was based in another country.
            | Have you built a privacy policy?
            | Which state management library do you like?
            | Why do you want to work at Globex?
    work    | Are you authorized to work lawfully in the United States?
    work    | Would you need Globex to sponsor you?
    home    | In which time zone are you?
    pay     | Salary requirements for this position
    work    | What is your status (work authorization)?
    pay     | Desired salary (must be a number)
    pay     | Desired salary (numbers only, e.g. 95000)
    pay     | What is your desired annual base salary (in dollars)?
    pay     | What salary are you looking for (whole numbers only)?
    start   | When will you be available to work as a full-time, permanent employee?
    adult   | Are you over 18?
            | Which event sponsorship are you proudest of?
            | Are you permitted to work at heights?
            | Which visa applications did you process in your last job?
            | How many office relocations have you managed?
            | Start date month
            | When can you start using our product?
            | Are you comfortable supervising 18 people?
            | Which pay plans have you administered?
            | What makes a privacy policy good, in your view?
            | LinkedIn Profile
"""))
def test_what_a_question_is_about(fact, label):
    assert w.topic(label) == fact


# ── self-identification ──────────────────────────────────────────────────────

MINE = {"gender": "man", "pronouns": "he", "hispanic": "no", "race": "white", "veteran": "never", "disability": "no", "rest": w.DECLINE}
WISH = "I don't wish to answer"
HAS = "Yes, I have a disability, or have had one in the past"
HAS_NOT = "No, I do not have a disability and have not had one in the past"
VETERAN = ["I am not a protected veteran", "I identify as one or more of the classifications of a protected veteran", WISH]
SERVED = ["I am not a protected veteran", "I identify as a veteran but not a protected veteran", WISH]
RACE = ["Asian", "Black or African American", "White", "Two or More Races", WISH]
LATINO = [*RACE, "Hispanic or Latino"]
SELF_ID = [                     # the question, its choices, what they said that differs, the field, the choice
    ("Gender", ["Male", "Female", "Decline To Self Identify"], {}, "gender", "Male"),
    ("What gender identity do you most closely identify with?", ["Woman", "Man", "Non-binary", WISH], {"gender": "nonbinary"}, "gender", "Non-binary"),
    ("Gender", ["Male", "Female", "Decline To Self Identify"], {"gender": w.DECLINE}, "gender", "Decline To Self Identify"),
    ("Gender", ["Male", "Female"], {"gender": "nonbinary"}, "gender", ""),
    ("Gender", ["Male", "Female"], {"gender": ""}, "gender", ""),
    ("Pronouns", ["She / Her", "He / Him / His", "They / Them"], {}, "pronouns", "He / Him / His"),
    ("What are your pronouns?", [], {}, "pronouns", ""),
    ("Are you Hispanic/Latino?", [*YES_NO, WISH], {}, "hispanic", "No"),
    ("Please identify your ethnicity.", ["Hispanic or Latino", "Not Hispanic or Latino", WISH], {}, "hispanic", "Not Hispanic or Latino"),
    ("Race", RACE, {"race": "black"}, "race", "Black or African American"),
    ("Race", RACE, {"race": "east asian"}, "race", "Asian"),
    ("Race/Ethnicity", LATINO, {}, "race", "White"),
    ("Race/Ethnicity", LATINO, {"hispanic": "yes"}, "race", ""),
    ("VeteranStatus", VETERAN, {}, "veteran", VETERAN[0]),
    ("Veteran Status", VETERAN, {"veteran": "protected"}, "veteran", VETERAN[1]),
    ("Veteran Status", VETERAN, {"veteran": "served"}, "veteran", VETERAN[0]),
    ("Veteran Status", SERVED, {"veteran": "served"}, "veteran", SERVED[1]),
    ("Veteran Status", ["I am a veteran", "I am not a protected veteran", WISH], {"veteran": "served"}, "veteran", ""),
    ("Disability Status", [HAS, HAS_NOT, WISH], {}, "disability", HAS_NOT),
    ("Disability Status", [HAS, HAS_NOT, WISH], {"disability": "yes"}, "disability", HAS),
    ("Do you have a disability?", ["Yes", "No, I do not have a disability that requires accommodation", WISH], {}, "disability", ""),
    ("Do you have a disability?", ["Yes, I have a disability and require an accommodation", "No", WISH], {"disability": "yes"}, "disability", ""),
    ("What sexual orientation do you most closely identify with?", ["Gay", "Straight", WISH], {}, "rest", WISH),
    ("Do you identify as transgender?", [*YES_NO, WISH], {"rest": ""}, "", ""),
    ("Do you identify as transgender?", [*YES_NO, WISH], {}, "rest", WISH),
    ("What is your age range?", ["18-29", "30 and over", WISH], {}, "rest", WISH),
    ("What age groups have you taught?", ["Under 10", "10 to 18", WISH], {}, "", ""),
    ("Are you comfortable working in a religious organization?", [*YES_NO, WISH], {}, "", ""),
    ("Gender" + " " * 900 + "?", ["Male", "Female"], {}, "gender", "Male"),
    ("Gender", ["Male", "Female", "Male " + "or so " * 90], {}, "gender", ""),
    # a bracket that says who the choice is not for, and ones that change nothing
    ("Race", ["White (not Middle Eastern)", "Asian", WISH], {}, "race", ""),
    ("Race", ["White (Not Hispanic or Latino)", "Asian (Not Hispanic or Latino)", WISH], {}, "race", "White (Not Hispanic or Latino)"),
    ("Race", ["White, Spanish", "White", "Asian", WISH], {"hispanic": "yes"}, "race", ""),
    ("Race", ["Black African", "Black Caribbean", "White", WISH], {"race": "black"}, "race", ""),
    ("Race", ["Black African", "White", WISH], {"race": "black"}, "race", ""),
    ("Race", ["White British", "White", WISH], {}, "race", ""),
    ("Race", ["Middle Eastern", "White", WISH], {"race": "mena"}, "race", ""),
    ("Race", ["Middle Eastern or North African", "White", WISH], {"race": "mena"}, "race", "Middle Eastern or North African"),
    ("Are you a veteran?", [*YES_NO, WISH], {}, "veteran", "No"),
    ("Are you a veteran?", ["Yes", "No", "I am a veteran's spouse"], {}, "veteran", ""),
    ("Protected Veteran Status", ["Yes, I am a veteran", "I am not a protected veteran", WISH], {"veteran": "served"}, "veteran",
     "I am not a protected veteran"),
    ("Do you have experience working with people of all religious backgrounds?", [*YES_NO, WISH], {}, "", ""),
    ("Do you need an accommodation?", [*YES_NO, WISH], {}, "", ""),
    ("Are you a military spouse?", [*YES_NO, WISH], {}, "", ""),
]


@pytest.mark.parametrize("label, options, other, field, want", SELF_ID)
def test_what_they_said_of_themselves(label, options, other, field, want):
    assert w.self_id({"label": label, "hint": "", "options": options}, {**MINE, **other}) == (field, want)


def test_self_id_help_text_is_read_and_nothing_saved_means_nothing_said():
    item = {"label": "Gender", "hint": "I consent to the use of my data for other roles.", "options": ["Male", "Female"]}
    assert w.self_id(item, MINE) == ("gender", "")
    assert w.self_id({**item, "hint": "Please identify your gender."}, MINE) == ("gender", "Male")
    assert w.self_id({"label": "Gender", "hint": "", "options": ["", ""]}, {}) == ("gender", "")


def test_the_page_offers_what_the_forms_choices_claim():
    fields = w.SELF_ID_FIELDS
    assert set(fields) == set(MINE)
    assert all(question and choices[-1][0] == w.DECLINE for question, choices in fields.values())
    assert [value for value, _ in fields["rest"][1]] == [w.DECLINE]
    assert dict(fields["disability"][1])["yes"] == HAS and dict(fields["disability"][1])["no"] == HAS_NOT
    assert all(set(w._SPELT[f]) == {v for v, _ in fields[f][1]} - {w.DECLINE} for f in w._SPELT)


# ── no sentence can hold it up ───────────────────────────────────────────────

def patterns(value):
    if isinstance(value, re.Pattern):
        yield value
    elif isinstance(value, dict):
        yield from (p for v in value.values() for p in patterns(v))
    elif isinstance(value, (list, tuple)):
        yield from (p for v in value for p in patterns(v))
    elif isinstance(value, str) and "(?:" in value:
        yield re.compile(value)


def test_words_said_over_and_over_are_soon_read():
    """A stranger writes the label, and a pattern that tries every way to share out its
    words would hold the board up for hours."""
    every = list(patterns([v for k, v in vars(w).items() if k.startswith("_") and not k.startswith("__")]))
    assert len(every) > 60
    said = [w._norm(label, "Globex") for _, label in [*WORK, *SAID]] + [w._norm(p, "Globex") for row in PRIVACY for p in row]
    runs = {" ".join(words[i:i + n]) for words in map(str.split, said) for i in range(0, len(words), 3) for n in (1, 2, 4)}
    began = time.perf_counter()
    for run in runs:
        text = (run + " ") * (w._SENTENCE // (len(run) + 1))
        for p in every:
            p.match(text)
            p.search(text)
    took = time.perf_counter() - began
    assert took / (len(runs) * len(every)) < 0.002


def test_a_form_or_a_resume_as_long_as_they_like():
    began = time.perf_counter()
    many = [f"{'Yes, I am authorized to work ' * 60}{i}" for i in range(250)]
    for company in ("," * 10_000, "Globex" + ", inc" * 2000, "Globex" + " " * 10_000, "Vandelay " * 2000, "V" * 20_000):
        ask("dallas", "Have you ever worked for Globex?", many, company=company)
        ask("dallas", f"Have you ever worked for {company[:900]}?", YES_NO, company=company)
        w.privacy_notice(READ_IT, company)
    for part in ("Clerk at Vandelay and Hooli. ", "V H ", "V.H.", "VanHo ", "((", "-\n"):
        ask(person(before={"cv": CLERK + part * (190_000 // len(part)), "also": part * 1000}), "Have you ever worked for Xanadu Yards?",
            YES_NO, company="Xanadu Yards")
    w.self_id({"label": "Race", "hint": "", "options": many}, MINE), w.asks_about([{"label": m} for m in many])
    assert time.perf_counter() - began < 10


@pytest.mark.parametrize("word", ["a", "or", "visa ", "do you ", "(e.g., H-1B) ", "in the US, ", "Privacy Policy and ", "? ", "((", "' "])
def test_a_label_as_long_as_they_like(word):
    began = time.perf_counter()
    for label in (word * (1000 // len(word)), word * (20_000 // len(word)), f"Do you live in {word * 90}?", f"Do you require {word * 60}?"):
        ask("dallas", label, YES_NO, hint=label)
        w.topic(label), w.privacy_notice(label, "Globex"), w.country_of({"place": label})
        w.self_id({"label": label, "hint": label, "options": [label, label]}, MINE)
    assert time.perf_counter() - began < 5
