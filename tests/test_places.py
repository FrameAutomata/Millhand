"""pipeline.places: is a posting's town within a search pass's radius?"""

import pytest

from pipeline import places
from pipeline.places import FAR, IN_STATE, NEAR, UNKNOWN


@pytest.mark.parametrize("text,verdict", [
    ("Addison, Texas, United States", NEAR),
    ("Fort Worth, TX, US", NEAR),
    ("Carrollton, TX, USA, 75006", NEAR),
    ("1234 Main St, Plano, TX 75024-1234", NEAR),
    ("Greenville TX", NEAR),
    ("Dallas - Metric", NEAR),               # names the pass's town, whatever follows
    ("Arlington", NEAR),                     # several states have one, and Texas's is close
    ("North Austin, TX", FAR),               # both let through by the first live run
    ("Texas Medical Center-Houston, Texas, United States", FAR),
    ("Crisis Center | Hays, KS", FAR),
    ("North Richland Hills, TX", NEAR),
    ("Smallville, TX", IN_STATE),            # no such town in the table
    ("Texas", IN_STATE),
    ("Greenville, NC", FAR),                 # the row career-ops' own filter dropped as not US
    ("Dallas, GA", FAR),
    ("El Paso, TX", FAR),
    ("Houston, Texas, 77065", FAR),
    ("Remote, Florida, USA", FAR),
    ("Toronto, Ontario, Canada", FAR),
    ("United States", UNKNOWN),
    ("", UNKNOWN),
])
def test_around_dallas(text, verdict):
    assert places.centre("Dallas, TX", "US", 50).judge(text) == verdict


def test_the_radius_is_the_passes_own():
    assert places.centre("Dallas, TX", "US", 5).judge("Fort Worth, TX") == FAR
    assert places.centre("Dallas, TX", "US", 250).judge("Houston, TX") == NEAR


def test_a_metro_crosses_state_lines_and_boroughs_count():
    new_york = places.centre("New York, NY", "US", 50)
    assert {new_york.judge(t) for t in ("Bronx, New York", "Brooklyn, NY", "Jersey City, NJ")} == {NEAR}
    assert new_york.judge("Albany, NY") == FAR
    assert places.centre("Washington, DC", "US", 50).judge("Smalltown, Washington") == FAR


def test_a_state_or_a_country_as_the_place():
    texas = places.centre("Texas", "US", 50)
    assert (texas.judge("El Paso, TX"), texas.judge("Tulsa, OK")) == (NEAR, FAR)
    usa = places.centre("United States", "US", 50)
    assert (usa.judge("Tulsa, OK"), usa.judge("United States")) == (NEAR, NEAR)
    assert usa.judge("London, United Kingdom") == FAR


@pytest.mark.parametrize("where,code,near,far", [
    ("Toronto, ON", "CA", "Mississauga, Ontario", "Ottawa, ON"),
    ("Montreal, QC", "CA", "Laval, Québec, Canada", "Quebec City, QC"),
    ("London, UK", "GB", "Croydon, England", "Manchester, United Kingdom"),
])
def test_outside_the_us(where, code, near, far):
    centre = places.centre(where, code, 50)
    assert (centre.judge(near), centre.judge(far)) == (NEAR, FAR)


def test_a_place_it_cannot_read_says_so():
    area = places.centre("The Triad", "US", 50)
    assert not area.placed
    assert area.judge("Triad, NC") == NEAR
    assert area.judge("Tulsa, OK") == UNKNOWN


@pytest.mark.parametrize("where,near", [
    ("Dallas-Fort Worth, TX", "Plano, TX"), ("Minneapolis/St. Paul, MN", "Saint Paul, MN"),
    ("Winston-Salem, NC", "High Point, NC")])
def test_a_metro_named_by_two_towns(where, near):
    assert places.centre(where, "US", 50).judge(near) == NEAR


def test_country_names():
    assert [places.country_code(n) for n in ("USA", "usa", "UK", "Canada", "worldwide", "")] == [
        "US", "US", "GB", "CA", None, None]
    assert places.country_code("Germany") == places.country_code("de") == "DE"
