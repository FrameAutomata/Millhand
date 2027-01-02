"""pipeline/countries.py: which country a posting is for, and the roles the board marks
by it. A role marked by mistake is one the person never sees, so most of what is here
are places that must not be called another country."""

import json
import os

import pytest

from pipeline import countries, kit_files, search_config
from pipeline.app import data

US = {"US"}


def offered(text, home):
    return countries.open_to(countries.offers(text), home)


REMOTE_US = "searches:\n  - {name: r, is_remote: true, location: United States, country_indeed: USA}\n"


@pytest.mark.parametrize("place, where", [
    ("Bangalore, India", "India"), ("Bengaluru", "India"), ("Bengaluru, IN", "India"), ("Remote, Canada", "Canada"),
    ("Remote (Canada only)", "Canada"), ("Canada-Remote", "Canada"), ("Toronto, ON", "Canada"), ("Toronto, CA", "Canada"),
    ("Remote - Ireland", "Ireland"), ("Ireland - Dublin", "Ireland"), ("Tbilisi, Georgia", "Georgia"), ("Remote, Germany, EMEA", "Germany"),
    ("Remote, Poland; Remote, Spain", "Poland, Spain"), ("Anywhere in Ireland", "Ireland"), ("India (US hours)", "India"), ("Canada (AMER)", "Canada"), ("Curitiba | On-site", "Brazil"),
    ("Canada; Ireland; Poland; Spain", "Canada, Ireland, Poland and others"),
])
def test_another_country(place, where):
    assert countries.elsewhere(place, US) == where
    assert countries.elsewhere(place, set()) == ""


@pytest.mark.parametrize("place", """
Austin, TX|Remote|Hybrid|Remote, US|Remote - US (Ohio)|US-Remote|United States|Anywhere|Worldwide|North America|Remote - LATAM|EMEA|APAC|Europe|
US, Canada|Canada, US|US/CAN|United States or Canada|Canada & US|Remote, Canada; Remote, United States|Toronto, ON / New York, NY|
India, Remote or US|Canada or anywhere in the Americas|Canada or Austin|Remote, excluding US|Toronto, Canada / +3 more|Germany/US|
London|Paris|Dublin|Vancouver|Birmingham|Hyderabad|Santiago|Sydney|Georgia|Lebanon|Jamaica|Jersey|
Vernon, CA|Ontario, CA|Dublin, CA|London, KY|Paris, TX|Moscow, ID|Lebanon, NH|Warsaw, IN|Peru, IL|Mexico, MO|Jamaica, NY|Panama City, FL|
Atlanta, Georgia|New Mexico|Israel, WV|China, TX|Newark, DE|Gary, IN|Remote, CA|Remote, IN|Remote, DE|CA|DE|IN|NA|N/A|WA|
San Juan, PR|Puerto Rico|Toronto, Canada; Remote|Remote · Toronto, Canada|Distributed · Toronto, Canada|Canada or anywhere|London, UK / Bay Area|
Bangalore, India; Bay Area|Toronto, Canada; Multiple locations|Canada, US East Coast|Toronto, Canada, NYC|London, UK, Silicon Valley|
Canada (Remote, North America)|Germany (Worldwide)|Poland - Global|Canada (+2 more)|Canada · Houston|UK - Boston|Spain · San Diego|Canada, USA|
Guam|SoHo|Metro|Federal|Friendly|Hub|Time|Best|Split|Of|To|Can|Say|
""".replace("\n", "").strip("|").split("|"))
def test_no_other_country_or_none_that_is_certain(place):
    assert countries.elsewhere(place, US) == ""


def test_a_list_too_long_to_read_whole_settles_nothing():
    assert countries.elsewhere("; ".join(["Toronto, ON"] * 12), US) == "Canada"
    assert countries.elsewhere("; ".join(["Toronto, ON"] * 40), US) == ""


@pytest.mark.parametrize("home, place, where", [
    ("CA", "San Francisco, CA", "United States"), ("CA", "Toronto, CA", ""), ("CA", "Remote, Canada", ""), ("CA", "Remote, US", "United States"),
    ("GB", "New London, CT", "United States"), ("GB", "London, UK", ""), ("GB", "London", ""), ("GB", "Sydney, Australia", "Australia"),
    ("DE", "Wilmington, DE", "United States"), ("DE", "Munich, DE", ""), ("US", "San Juan, PR", ""), ("IN", "Gary, IN", "United States")])
def test_for_people_who_live_elsewhere(home, place, where):
    assert countries.elsewhere(place, {home}) == where


@pytest.mark.parametrize("passes, codes", [
    ([{"location": "Austin, TX"}], US), ([{"country_indeed": "USA", "location": "Dallas"}], US),
    ([{"country_indeed": "USA"}, {"country_indeed": "Canada"}], {"US", "CA"}), ([{"country_indeed": "UK", "location": "Austin, TX"}], {"GB", "US"}),
    ([{"location": "Berlin, Germany"}], {"DE"}), ([{"location": "Berlin"}], set()), ([{"location": ""}], set()), ([{}], set()),
    *(([{"country_indeed": "USA", "location": where}], set()) for where in ("Worldwide", "Anywhere", "Europe", "European Union", "Latin America")),
    ([{"country_indeed": "USA"}, {"is_remote": True}], set()), ([{"country_indeed": "worldwide"}], set()), ([], set()),
])
def test_where_the_person_searches(passes, codes):
    """A pass that may look anywhere means that nowhere is certain to be elsewhere."""
    assert countries.searched({"searches": passes}) == codes


@pytest.mark.parametrize("town, land", [("Toronto", "CA"), ("London", "GB"), ("Dublin", "IE"), ("Berlin", "DE"), ("Hyderabad", "IN")])
def test_a_town_alone_counts_wherever_there_is_one(town, land):
    """Setup writes "USA" beside one it doesn't know."""
    assert {"US", land} <= countries.searched({"searches": [{"country_indeed": "USA", "location": town}]})


def test_the_older_shape_of_the_config_and_none_at_all():
    assert countries.searched({"search": {"country_indeed": "USA"}}) == US
    assert countries.searched({}) == countries.searched(None) == frozenset()


@pytest.mark.parametrize("text", [
    "We are open to candidates located anywhere in Canada or the United States for this position.",
    "This is a remote position and we're considering candidates in the US or Canada.",
    "We are actively hiring for this role in the US and Canada.", "Remote (US / Canada)", "You can work from anywhere in the world.",
    "You’ll need to be based in North America and available during the team’s core hours.",
    "We are considering candidates based in the US and Canada only, within the Eastern time zone.",
    "About us.\nThis position is open to candidates based in the UK or the US - East Coast.\nBenefits.",
    "This role is remote and can be executed globally.", "This is a fully remote role open to candidates globally.", "Remote - Worldwide",
    "It can be executed from anywhere, with the ability to operate in GMT to GMT+4 timezones preferred.",
    "It can be executed from anywhere in Europe and the US East Coast, with the ability to operate in GMT-5 to GMT+1 timezones required.",
    "Remote team – need someone based in North America", "You can live and work anywhere you want.", "Candidates can be located anywhere.",
    "US-based or international candidates may be considered based on time zone and team structure.", "Remote - AMER",
    "We are open to candidates in any country.", "You can apply to work remotely in any country in which we have a physical presence.",
    "Our team is fully remote and we are hiring in the US and Canada.", "Open to candidates in New York or Toronto.",
    "We are open to remote candidates in the US who can overlap with European hours.", "This role can be based in our San Francisco or Vancouver office.",
    "This role will be based in one of our offices — San Francisco, Seattle, Vancouver.", "Location is flexible for the right candidate.",
    "Canadian or US-based candidates may be considered, depending on the team.", "Note: Anyone from around the world can apply for this role.",
    "Fully remote across Latin America, with an additional location option in Miami.", "Location: Austin or Toronto", "- Based in Toronto or Austin",
])
def test_a_text_that_offers_it_to_people_at_home(text):
    assert offered(text, US)


@pytest.mark.parametrize("text", [
    "", "You will work from Toronto.", "Join us in Canada, where candidates love us.",
    "You will work with teams based in the US.", "You'll be working with stakeholders that are mostly based in North America.",
    "The salary range for this level is for residents of the United States only.", "You must be authorized to work in the United States.",
    "You will work adjusted hours with colleagues located in the US.", "This role is remote within Canada.",
    "You can work from anywhere in Canada.", "Work closely with our US-based legal teams.", "We work in a globally distributed, remote-first team.",
    "Applicants in the United States of America have rights under Federal Employment Laws.", "100% Remote, Global Culture", "Remote-Global",
    "Los Angeles applicants can review the Fair Chance Act here.", "Experience working with customers in any country.",
    "The salary range for candidates located in New York is higher.", "We are certified as a Great Place to Work® in the U.S., the UK and Singapore.",
    "The ability to work from Toronto on a schedule that overlaps most of US working hours.", "Our platform lets people build from anywhere in the world with their teams.",
    "Location is flexible to major EU cities", "We hire for teams in the US.", "Office locations: New York, Toronto",
    "As a Work Anywhere company, we support your flexibility to work from home or in the office.", "- Work Anywhere", "We serve people from around the world.",
    "You have the flexibility to work from anywhere for up to 4 weeks per year.", "We are open to people who work from anywhere for the respective region.",
    "US Applicants: View Employee Rights, Know Your Rights, and E-Verify Notice of Participation.", "For US based roles only, please note this.",
    "We participate in the E-Verify Program for all U.S. based roles.", "FOR CANDIDATES SEEKING TO WORK IN US OFFICES ONLY:",
    "U.S. roles are typically open for an average of 55 days.", "Candidates requiring a reasonable accommodation for a job in the United States should write to us.", "Our policies give US applicants rights under federal laws.", "You will act for work done by our company outside of the United States.",
])
def test_a_text_that_does_not(text):
    assert not offered(text, US)


def test_which_names_count_is_up_to_where_they_search():
    text = "This position is open to candidates based in the UK."
    assert offered(text, {"GB"}) and not offered(text, US)
    assert offered("This role can be based in Munich or London.", {"GB"}) and countries.country_of(["london", "ontario", "canada"]) == "CA"
    assert offered("Candidates can live anywhere in Europe.", {"DE"}) and not offered("Candidates can live anywhere in Europe.", US)


# ── the rows on the board ────────────────────────────────────────────────────

INDEED = "https://www.indeed.com/viewjob?jk=00000000000000a{}"


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(search_config, "ROOT", tmp_path)
    monkeypatch.delenv("SEARCH_CONFIG", raising=False)
    co = tmp_path / "career-ops"
    (co / "data").mkdir(parents=True)
    (tmp_path / "config").mkdir()

    def search(text):
        (tmp_path / "config" / "search.yml").write_text(text, encoding="utf-8")

    def role(n, place=None, status="confirmed", notes="", url=INDEED, **more):
        with open(co / "data" / "applications.md", "a", encoding="utf-8") as f:
            if n == 1:
                f.write("# Applications Tracker\n\n| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
                        "|---|---|---|---|---|---|---|---|---|\n")
            f.write(f"| {n} | 2026-12-01 | Co {n} | Engineer | 4.5/5 | Evaluated | - | [{n}](reports/{n}.md) | {url.format(n)}{notes} |\n")
        if place is not None:
            path = kit_files.kit_dir(co, url.format(n), "Engineer") / kit_files.EMPLOYER_JSON
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"status": status, "url": "https://a.example/1", "place": place, **more}), encoding="utf-8")
            return path

    def areas(**how):
        return [r["area"] for r in data.parse_applications(co / "data" / "applications.md", **how)]
    search(REMOTE_US)
    role.search, role.areas, role.co = search, areas, co
    return role


def test_a_role_whose_employer_wants_people_in_another_country_is_marked(board):
    board(1, "Bangalore, India")
    board(2, "Remote, Canada", url="https://careers.example.com/{}")
    board(3, "Remote, United States")
    board(4)
    board(5, "Remote, Canada", status="unsure")
    board(6, "")
    assert board.areas() == ["India", "Canada", "", "", "", ""]


def test_also_while_its_evaluation_is_not_merged_yet(board):
    board(1, "Bangalore, India")
    (board.co / "data" / "applications.md").unlink()
    additions = board.co / "batch" / "tracker-additions"
    additions.mkdir(parents=True)
    (additions / "1.tsv").write_text(f"1\t2026-12-01\tCo 1\tEngineer\tEvaluated\t4.5/5\t-\t[1](reports/1.md)\t{INDEED.format(1)}\n", encoding="utf-8")
    assert [r["area"] for r in data.load_jobs(board.co)["rows"]] == ["India"]


def test_a_wider_search_brings_it_back(board):
    board(1, "Remote, Canada")
    assert board.areas() == ["Canada"]
    board.search(REMOTE_US + "  - {name: c, is_remote: true, country_indeed: Canada}\n")
    assert board.areas() == [""]
    board.search("searches:\n  - {name: r, is_remote: true}\n")
    assert board.areas() == [""]


def test_whom_its_text_offers_it_to_is_asked_of_every_search_too(board):
    board(1, "Remote, Canada", offers="CA US")
    board(2, "Remote, Canada", offers="CA DE")
    board(3, "Remote, Canada", offers="*")
    assert board.areas() == ["", "Canada", ""]
    board.search("search: {country_indeed: Germany}\n")
    assert board.areas() == ["Canada", "", ""]


def test_an_evaluation_that_names_a_place_at_home_is_believed(board):
    board(1, "Remote, Canada", notes=" — Work location: Hybrid Austin, TX")
    board(2, "Remote, Canada", notes=" — Work location: Remote")
    board(3, "Remote, Canada", notes=" — Work location: On-site Toronto, ON")
    assert board.areas(commutable=["Austin, TX"]) == ["", "Canada", "On-site Toronto, ON"]


def test_what_is_found_later_counts_and_what_cannot_be_read_does_not(board):
    path = board(1, "Remote, Canada")
    assert board.areas() == ["Canada"]
    path.write_text(json.dumps({"status": "confirmed", "url": "https://a.example/1", "place": "Remote, US"}), encoding="utf-8")
    os.utime(path, ns=(1, 1))
    assert board.areas() == [""]
    for broken in ("{", "[]", '"x"', '{"status": "confirmed"}', '{"status": "confirmed", "place": 7}'):
        path.write_text(broken, encoding="utf-8")
        assert board.areas() == [""]


def test_a_row_with_no_link_is_no_trouble(board):
    board(1, "Remote, Canada")
    board(2, url="")
    assert board.areas() == ["Canada", ""]
