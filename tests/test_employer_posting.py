"""pipeline/employer_posting.py: when the employer's own posting counts as certainly
the same job, what is kept, and what is asked again. career-ops itself is stood in
for here; test_employer_posting_contract.py holds that to the real scripts."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from pipeline import career_ops_map, countries, cover_letters, kit_files, screen
from pipeline import employer_posting as ep

TEXT = " ".join(f"We need someone who can keep system {n} running and explain it to people." for n in range(30))
OTHER = " ".join(f"Sell product {n} to dentists across the region and report on what they bought." for n in range(30))
AREAS = career_ops_map.areas([
    {"name": "local", "location": "Dallas, TX", "distance": 50},
    {"name": "remote", "is_remote": True, "location": "United States"}])
LINK = "https://job-boards.greenhouse.io/acme/jobs/1"


def listed(location="Dallas, TX", text=TEXT, title="Support Engineer", n=1, **more):
    return {"url": f"https://job-boards.greenhouse.io/acme/jobs/{n}", "title": title,
            "location": location, "text": text, "closed": False, **more}


def found(*jobs, match="exact", **more):
    return {"verdict": "found", "match": match, "live": "open", "jobs": list(jobs), **more}


def decide(answer, jd=TEXT, title="Support Engineer"):
    return ep.decide(title, jd, answer, AREAS)


class TestTheSameJob:
    def test_title_text_and_place_agree(self):
        assert decide(found(listed())) == ep.Posting(
            ep.CONFIRMED, url=LINK, reason="Same title and description on the employer's own site.")

    def test_markdown_escapes_and_entities_do_not_make_it_another_text(self):
        assert decide(found(listed(text=TEXT.replace("explain it", "explain&nbsp;it"))),
                      jd=TEXT.replace(".", r"\.").replace("system", "**system**")).status == ep.CONFIRMED

    def test_a_link_from_the_posting_needs_no_title_or_place(self):
        assert decide(found({"url": LINK, "text": TEXT}, match="origin")).status == ep.CONFIRMED

    def test_a_role_found_on_the_employers_site_is_its_own_posting(self):
        assert decide({"verdict": "employer_url", "match": "", "jobs": [{"url": LINK}]}, jd="").url == LINK

    def test_offices_listed_on_a_remote_role_do_not_rule_it_out(self):
        assert decide(found(listed("San Francisco · New York · London"))).status == ep.CONFIRMED


class TestWhereItIs:
    """The page a job board's posting links to is the same job. Where it is, is kept."""

    def _linked(self, location, text="", verdict="employer_url"):
        return decide({"verdict": verdict, "match": "origin", "live": "open", "jobs": [listed(location, text=TEXT + " " + text, title="")]})

    @pytest.mark.parametrize("verdict", ["employer_url", "found"])
    @pytest.mark.parametrize("place", ["Bangalore, India", "Remote, Canada", "Dallas, TX", "Toronto, Canada | Austin, TX", ""])
    def test_a_linked_page_is_the_same_job_wherever_it_is(self, verdict, place):
        posting = self._linked(f" {place} ", verdict=verdict)
        assert (posting.status, posting.url, posting.place) == (ep.CONFIRMED, LINK, place)

    @pytest.mark.parametrize("location, text, kept, offers", [
        ("Remote, Canada", "This role is open to candidates residing in the US or Canada.", "Remote, Canada", "CA US"),
        ("Remote, Canada", "You can live and work anywhere.", "Remote, Canada", "*"),
        ("Remote, Canada", "You will work with teams based in the US.", "Remote, Canada", ""),
        ("", "You can live and work anywhere.", "", ""), ("Canada " * 60, "", "", ""), ("Canada\x07", "", "", ""),
    ])
    def test_whom_its_text_offers_it_to_is_kept_beside_it(self, location, text, kept, offers):
        posting = self._linked(location, text)
        assert (posting.status, posting.place, posting.offers) == (ep.CONFIRMED, kept, offers)

    @pytest.mark.parametrize("location", ["Toronto, ON", "Bengaluru", "Munich", "Mexico City", "Toronto, Canada"])
    def test_one_found_by_its_name_for_another_country_is_not_this_job(self, location):
        """However its place is written. The role stays on the board, and isn't marked."""
        assert decide(found(listed(location))).status == ep.UNSURE

    def test_nor_is_its_place_kept_when_it_is(self):
        for text in ("", " We are open to candidates in the US and Canada."):
            posting = decide(found(listed("Toronto, ON" if text else "Dallas, TX", text=TEXT + text)))
            assert (posting.status, posting.place, posting.offers) == (ep.CONFIRMED, "", "")

    def test_one_open_in_two_countries_is_not_abroad(self):
        assert decide(found(listed("US, Canada"))).status == ep.CONFIRMED
        assert decide(found(listed("Toronto, Canada"))).status == ep.UNSURE


class TestNotCertain:
    @pytest.mark.parametrize("answer, status, says", [
        (found(listed(text=OTHER)), ep.UNSURE, "description differs"),
        (found(listed(text="Too short.")), ep.UNSURE, "could not be compared"),
        (found(listed(text="")), ep.UNSURE, "could not be compared"),
        (found(listed(), match="near"), ep.UNSURE, "similar title"),
        (found(listed(title="Account Executive"), match="origin"), ep.UNSURE, "another title"),
        (found(listed("Remote Canada")), ep.UNSURE, "another country"),
        (found(listed("London, UK")), ep.UNSURE, "another country"),
        (found(listed(closed=True)), ep.CLOSED, "closed"),
        (found(listed(), live="closed"), ep.CLOSED, "closed"),
        ({"verdict": "board_without_role"}, ep.NOT_LISTED, "does not have it"),
        ({"verdict": "no_board"}, ep.NOT_FOUND, "not found"),
        ({"verdict": "unidentified"}, ep.NOT_FOUND, "not found"),
        ({"verdict": "something new", "jobs": [listed()]}, ep.NOT_FOUND, "not found"),
        ({"error": "out of time"}, ep.NOT_CHECKED, "could not be checked"),
        ({}, ep.NOT_CHECKED, "could not be checked"),
    ])
    def test_is_said_and_gives_no_link_to_act_on(self, answer, status, says):
        posting = decide(answer)
        assert posting.status == status and says in posting.reason
        assert posting.url == ""

    def test_two_requisition_numbers(self):
        posting = decide(found(listed(text=TEXT + " Requisition ID: R-20002")), jd=TEXT + " Requisition ID: R-10001")
        assert posting.status == ep.UNSURE and "requisition" in posting.reason

    def test_an_unread_description_on_our_side(self):
        assert decide(found(listed()), jd="").status == ep.UNSURE


class TestOneTitleListedSeveralTimes:
    def test_the_one_in_reach_is_taken(self):
        posting = decide(found(listed("Remote Canada", n=1), listed("Remote US", n=2)))
        assert (posting.status, posting.url[-1]) == (ep.CONFIRMED, "2")

    def test_two_in_reach_are_not_told_apart(self):
        posting = decide(found(listed("Dallas, TX", n=1), listed("Remote US", n=2)))
        assert posting.status == ep.UNSURE and "2 times" in posting.reason

    def test_none_in_reach(self):
        assert decide(found(listed("Boston, MA", n=1), listed("Denver, CO", n=2))).status == ep.UNSURE

    def test_one_whose_text_was_not_read_may_be_it_too(self):
        assert decide(found(listed("Boston, MA", n=1), listed("Dallas, TX", n=2, text=""))).status == ep.UNSURE

    def test_a_different_text_rules_the_other_out(self):
        assert decide(found(listed("Boston, MA", n=1), listed("Dallas, TX", n=2, text=OTHER))).url[-1] == "1"


# ── looking up, and what is kept ─────────────────────────────────────────────

def job(n, url=None, role="Support Engineer"):
    return SimpleNamespace(num=str(n), company="Acme", role=role,
                           url=url or f"https://www.linkedin.com/jobs/view/{1000 + n}")


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = SimpleNamespace(co=tmp_path / "career-ops", asked=[], links={}, fetched=[], jd=TEXT,
                        answer=lambda j: found(listed()))

    def ask(career_ops, jobs, links):
        w.asked.append([j.num for j in jobs])
        w.links = links
        return {i: a for i, j in enumerate(jobs) if (a := w.answer(j)) is not None}

    def fetch(url, *, public_only):
        w.fetched.append(url)
        return w.jd
    monkeypatch.setattr(ep, "_ask", ask)
    monkeypatch.setattr(cover_letters, "_fetched_jd", fetch)
    monkeypatch.setattr(screen, "fetch_indeed_employer_links", lambda urls: {u: LINK for u in urls})
    return w


class TestFind:
    def test_an_answer_is_kept_and_not_asked_for_again(self, world):
        one = job(1)
        first = ep.find(world.co, [one], AREAS)
        assert first["1"].status == ep.CONFIRMED and ep.find(world.co, [one], AREAS) == first
        assert world.asked == [["1"]] and len(world.fetched) == 1
        assert kit_files.read_jd(world.co, one.url, one.role) == TEXT       # LinkedIn is asked once

    def test_force_asks_again(self, world):
        ep.find(world.co, [job(1)], AREAS)
        ep.find(world.co, [job(1)], AREAS, force=True)
        assert len(world.asked) == 2 and len(world.fetched) == 1

    def test_an_old_answer_is_asked_for_again(self, world):
        ep.find(world.co, [job(1)], AREAS)
        later = datetime.now(timezone.utc) + timedelta(days=ep.FRESH_DAYS, minutes=1)
        assert ep.saved(world.co, job(1)).status == ep.CONFIRMED
        assert ep.saved(world.co, job(1), days=ep.FRESH_DAYS, now=later) is None

    @pytest.mark.parametrize("text", ["", "[]", "{}", '{"status": "confirmed"}', "not json"])
    def test_a_damaged_file_is_no_answer(self, world, text):
        folder = kit_files.kit_dir(world.co, job(1).url, job(1).role)
        folder.mkdir(parents=True)
        (folder / kit_files.EMPLOYER_JSON).write_text(text, encoding="utf-8")
        assert ep.saved(world.co, job(1)) is None

    def test_what_the_lookup_never_reached_is_not_kept(self, world):
        world.answer = lambda j: None
        assert ep.find(world.co, [job(1)], AREAS)["1"].status == ep.NOT_CHECKED
        assert ep.saved(world.co, job(1)) is None

    def test_nor_is_one_whose_own_description_could_not_be_read(self, world):
        world.jd = ""
        assert ep.find(world.co, [job(1)], AREAS)["1"].status == ep.UNSURE
        assert ep.saved(world.co, job(1)) is None

    def test_indeed_gives_the_employers_link(self, world):
        indeed = job(1, "https://www.indeed.com/viewjob?jk=abcdef0123456789")
        ep.find(world.co, [indeed, job(2)], AREAS)
        assert world.links == {indeed.url: LINK}

    @pytest.mark.parametrize("error, says", [(ImportError(), "no jobspy"), (RuntimeError(), "did not answer")])
    def test_without_indeeds_links_the_title_is_looked_up_and_a_miss_is_not_kept(
            self, world, monkeypatch, capsys, error, says):
        def fail(urls):
            raise error
        monkeypatch.setattr(screen, "fetch_indeed_employer_links", fail)
        world.answer = lambda j: {"verdict": "no_board"}
        indeed = job(1, "https://www.indeed.com/viewjob?jk=abcdef0123456789")
        assert ep.find(world.co, [indeed], AREAS)["1"].status == ep.NOT_FOUND
        assert ep.saved(world.co, indeed) is None and says in capsys.readouterr().out

    def test_a_request_indeed_refuses_costs_only_its_own_roles(self, world, monkeypatch):
        """Dropping them all left a whole day with no links (the daily asks for hundreds)."""
        jobs = [job(n, f"https://www.indeed.com/viewjob?jk={n:016x}") for n in (1, 2, 3)]
        monkeypatch.setattr(screen, "_INDEED_BATCH_SIZE", 1)

        def fetch(urls):
            if urls == [jobs[1].url]:
                raise RuntimeError("429")
            return {u: LINK for u in urls}
        monkeypatch.setattr(screen, "fetch_indeed_employer_links", fetch)
        world.answer = lambda j: {"verdict": "no_board"}
        ep.find(world.co, jobs, AREAS)
        assert world.links == {jobs[0].url: LINK, jobs[2].url: LINK}
        assert [ep.saved(world.co, j) is not None for j in jobs] == [True, False, True]


class TestKeepingWhatTheDailyFound:
    KEY = "0123456789abcdef"
    NEW = {"status": ep.CONFIRMED, "url": LINK, "reason": "Same.", "maybe": "",
           "checked": "2026-12-02T10:00:00+00:00"}

    def _keep(self, tmp_path, **changed):
        given = tmp_path / "given.json"
        given.write_text(json.dumps({**self.NEW, **changed}), encoding="utf-8")
        return ep.keep(tmp_path / "co", self.KEY, given)

    def _kept(self, tmp_path):
        return json.loads((tmp_path / "co" / kit_files.KITS_DIR / self.KEY / "employer.json").read_text())

    def test_the_newer_answer_wins(self, tmp_path):
        assert self._keep(tmp_path) and self._kept(tmp_path) == {**self.NEW, "place": "", "offers": ""}     # a daily from before there was one
        assert not self._keep(tmp_path, reason="The same day's again.")
        assert not self._keep(tmp_path, checked="2026-12-01T10:00:00+00:00")
        assert self._keep(tmp_path, status=ep.CLOSED, url="", checked="2026-12-03T10:00:00+00:00")
        assert self._kept(tmp_path)["status"] == ep.CLOSED

    @pytest.mark.parametrize("bad", [
        {"url": "javascript:alert(1)"}, {"url": "javascript://a.example/%0aalert(1)"},
        {"url": "file:///etc/passwd"}, {"url": "https:///x"},
        {"url": "https://a.example/" + "x" * ep.MAX_LINK}, {"url": ""},
        {"status": ep.UNSURE}, {"status": ep.UNSURE, "url": "", "maybe": "javascript:x"},
        {"status": "great"}, {"status": ep.NOT_CHECKED, "url": ""}, {"reason": "x" * (ep.MAX_REASON + 1)},
        {"place": "x" * (countries.MOST + 1)}, {"place": "Canada\n| x"}, {"offers": "US; rm"}, {"offers": "US " * 301},
        {"checked": "2999-01-01T00:00:00+00:00"}, {"checked": "2026-12-02T10:00:00"}, {"checked": ""}])
    def test_what_this_module_would_not_have_saved_is_refused(self, tmp_path, bad):
        assert not self._keep(tmp_path, **bad) and not (tmp_path / "co").exists()

    @pytest.mark.parametrize("key", ["", "../../x", "0123456789abcdef\n"])
    def test_only_a_kit_key(self, tmp_path, key):
        with pytest.raises(ValueError):
            ep.keep(tmp_path, key, tmp_path / "x")


class TestIndeedsEmployerLinks:
    def test_only_links_that_leave_indeed(self, monkeypatch):
        urls = [f"https://www.indeed.com/viewjob?jk={k * 16}" for k in "abc"]
        monkeypatch.setattr(screen, "_fetch_jobdata", lambda keys, fields, timeout: [
            {"key": "a" * 16, "recruit": {"viewJobUrl": LINK}},
            {"key": "b" * 16, "recruit": {"viewJobUrl": urls[1]}},
            {"key": "c" * 16, "recruit": None}, {}])
        assert screen.fetch_indeed_employer_links(urls) == {urls[0]: LINK}
