"""pipeline/packets.py: which roles are got ready each day, what they cost, and that
nothing sent or logged names one."""

import json
from types import SimpleNamespace

import pytest

from pipeline import apply_kit, kit_files, notices, packets, role_select, search_config
from pipeline.app import data, features

OWNER = "https://board.example/"
HOOK = "https://discord.example/api/webhooks/1/x"
HEAD = ("| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
        "|---|------|---------|------|-------|--------|-----|--------|-------|\n")
RECRUITER = "Our client, a leading firm, is hiring. We are a staffing agency and the end client is confidential."


def _url(n):
    return f"https://www.linkedin.com/jobs/view/40000000{n:02d}"


@pytest.fixture
def day(tmp_path, monkeypatch):
    """A tracker, and stand-ins for what a build and a check fetch or pay for:
    `day.rows` to fill, `day.run()` for a day's run, `day.built` in order."""
    co, sent = tmp_path / "career-ops", []
    (co / "data").mkdir(parents=True)
    h = SimpleNamespace(co=co, rows=[], built=[], checked=[], gone=set(), broken=set(), sent=sent, current=set(),
                        status=204)

    def row(n, company, score=4.2, *, status="Evaluated", on="2026-12-01", notes="", role="Analyst"):
        h.rows.append(f"| {n} | {on} | {company} | {role} | {score}/5 | {status} | ❌ | [{n:03d}](reports/{n:03d}-x.md) | "
                      f"{_url(n)}{notes} |\n")
    h.row = row

    def build(co_, root, r, *, spend=None, **kw):
        h.built.append(r["company"])
        h.how = kw
        print(f"[kit] {r['company']}: a line that names it")
        if r["company"] in h.broken:
            raise RuntimeError(f"the AI refused {r['company']}")
        h.current.add(r["num"])
    monkeypatch.setattr(apply_kit, "build", build)
    monkeypatch.setattr(apply_kit, "would_spend", lambda co_, r: r["num"] not in h.current)
    monkeypatch.setattr(features, "kit_gaps", lambda co_, hosted: [])

    def classify(jobs, url_of, **kw):
        for job in jobs:
            h.checked.append(job.company)
            yield job, "expired" if job.company in h.gone else "uncertain", "", ""
    monkeypatch.setattr(packets.screen, "classify_liveness_each", classify)
    monkeypatch.setenv(notices.WEBHOOK_ENV, HOOK)
    monkeypatch.setenv(notices.BOARD_URL_ENV, OWNER)
    monkeypatch.setattr(search_config, "ROOT", tmp_path)
    monkeypatch.setattr(packets.time, "sleep", lambda s: None)

    class Reply:
        def __enter__(self):
            return SimpleNamespace(status=h.status)

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout=None):
        sent.append((req.full_url, json.loads(req.data)))
        return Reply()

    def run(limit=5, **kw):
        (co / "data" / "applications.md").write_text(HEAD + "".join(h.rows), encoding="utf-8")
        return packets.run(co, tmp_path, limit=limit, owner=False, urlopen=urlopen, **kw)
    h.run = run
    h.names = lambda kind="ready": [
        r["company"] for r in _flagged(co) if r["packet"] == kind]
    return h


def _flagged(co):
    rows = data.parse_applications(co / "data" / "applications.md")
    packets.flag(co, rows)
    return rows


class TestWhichRoles:
    def test_the_best_few_newest_first_among_equals(self, day):
        day.row(1, "Low", 4.0)
        day.row(2, "Older", 4.2)
        day.row(3, "Newer", 4.2, on="2026-12-09")
        day.row(4, "Best", 4.6)
        day.row(5, "Weak", 3.9)
        assert day.run(limit=3) == 0
        assert day.built == ["Best", "Newer", "Older"]

    def test_left_out(self, day):
        day.row(1, "Applied Co", status="Applied")
        day.row(2, "Far Co", notes=" — Work location: On-site Chicago, IL")
        day.row(3, "Skipped Co", notes=" — Decision: Skip")
        day.row(4, "Gone Co")
        day.row(5, "Good Co")
        day.gone.add("Gone Co")
        jobs = [SimpleNamespace(num="2", url=_url(2), role="Analyst", area="On-site Chicago, IL", score=4.2)]
        assert packets.candidates([{"num": "2"}], jobs) == []          # demoted elsewhere, left out here
        day.run()
        assert "Applied Co" not in day.built and "Skipped Co" not in day.built and "Gone Co" not in day.built
        assert "Good Co" in day.names()

    def test_no_more_than_two_at_one_employer_counting_those_applied_to(self, day):
        day.row(1, "Acme", status="Applied")
        for n in (2, 3, 4):
            day.row(n, "Acme", role=f"Analyst {n}")
        day.row(5, "Globex", 4.0)
        day.run()
        assert day.built == ["Acme", "Globex"]

    def test_one_job_posted_twice_is_got_ready_once(self, day):
        """The second listing spelled the employer as HTML, and cost a second kit."""
        day.row(1, "Smith & Co", role="Engineer")
        day.row(2, "Smith &amp; Co", role="Engineer")
        day.row(3, "Acme", role="Engineer", status="Applied")
        day.row(4, "Acme", role="Engineer")
        day.run()
        assert day.built in (["Smith & Co"], ["Smith &amp; Co"])

    def test_a_recruiter_naming_no_employer_waits_for_the_person(self, day):
        day.row(1, "Hidden Staffing")
        day.row(2, "Acme")
        kit_files.save_jd(day.co, _url(1), "Analyst", RECRUITER)
        day.run()
        assert day.built == ["Acme"] and day.names("ask") == ["Hidden Staffing"]
        assert "1 role needs a decision from you first." in day.sent[0][1]["content"]

    def test_the_employer_saying_it_is_closed_counts(self, day, monkeypatch):
        day.row(1, "Acme")
        monkeypatch.setattr(apply_kit, "_employer", lambda co, job: {"closed": True})
        day.run()
        assert day.built == [] and day.names() == [] and day.sent == []

    def test_a_link_it_cannot_check_is_open(self, day):
        job = role_select.ApplyJob("1", "Acme", "Analyst", "https://careers.acme.example/1", 4.2)
        assert packets._closed(day.co, job) is False and day.checked == []


class TestWhatItCosts:
    def test_an_untouched_day_builds_nothing_new(self, day):
        day.row(1, "Acme")
        day.row(2, "Globex")
        day.run(limit=1)
        day.run(limit=1)
        assert len(day.built) == 1
        assert [m["content"].splitlines()[0] for _, m in day.sent] == [
            "1 role is ready to apply to by hand.", "1 role is ready to apply to by hand, none of them new."]

    def test_a_role_applied_to_makes_room_for_the_next(self, day):
        day.row(1, "Acme", 4.5)
        day.row(2, "Globex")
        day.run(limit=1)
        day.rows[0] = day.rows[0].replace("Evaluated", "Applied")
        day.run(limit=1)
        assert day.built == ["Acme", "Globex"] and day.names() == ["Globex"]

    def test_a_dead_ai_stops_after_three_and_says_so_once(self, day):
        for n in range(1, 8):
            day.row(n, f"Co {n}")
            day.broken.add(f"Co {n}")
        assert day.run() == 1
        assert len(day.built) == packets.MAX_FAILURES
        assert day.sent[0][1]["content"].startswith("New ones couldn't be prepared today.")

    def test_one_failure_is_not_all(self, day):
        day.row(1, "Bad", 4.5)
        day.row(2, "Good")
        day.broken.add("Bad")
        assert day.run() == 0 and day.names() == ["Good"]

    def test_no_key_builds_nothing(self, day, monkeypatch):
        day.row(1, "Acme")
        gap = features.Gap("no_key", "you", "There is no AI key.")
        monkeypatch.setattr(features, "kit_gaps", lambda co, hosted: [gap])
        assert day.run() == 1 and day.built == []


class TestNoNames:
    def test_neither_the_message_nor_the_log_names_a_role(self, day, capfd):
        day.row(1, "Acme", 4.7)
        day.row(2, "Globex")
        day.broken.add("Globex")
        day.run()
        (url, body), = day.sent
        said = json.dumps(body) + "".join(capfd.readouterr())
        for private in ("Acme", "Globex", "Analyst", "4.7", "4.2", "linkedin"):
            assert private not in said
        assert url == HOOK and body["content"] == "1 role is ready to apply to by hand.\nhttps://board.example/#ready"
        assert body["allowed_mentions"] == {"parse": []}
        kept = (day.co / packets.PACKETS_LOG).read_text(encoding="utf-8")
        assert "Acme" in kept and "the AI refused Globex" in kept        # for the person, on this machine

    @pytest.mark.parametrize("hook", ["", "discord.example/x", "http://discord.example/x"])
    def test_an_unusable_link_sends_nothing_and_is_not_shown(self, day, monkeypatch, capfd, hook):
        monkeypatch.setenv(notices.WEBHOOK_ENV, hook)
        day.row(1, "Acme")
        assert day.run() == 0 and day.sent == []
        said = "".join(capfd.readouterr())
        assert notices.WEBHOOK_ENV in said and "discord.example" not in said

    def test_nothing_to_say_says_nothing(self, day):
        assert day.run() == 0 and day.sent == []

    def test_no_send(self, day):
        day.row(1, "Acme")
        day.run(notify=False)
        assert day.names() == ["Acme"] and day.sent == []


class TestTheBoardsMark:
    def test_only_a_role_still_evaluated_is_marked(self, day):
        day.row(1, "Acme")
        day.row(2, "Globex")
        day.run()
        rows = _flagged(day.co)
        assert [r["packet"] for r in rows] == ["ready", "ready"]
        rows[0]["status_canonical"] = "Applied"
        packets.flag(day.co, rows)
        assert [r["packet"] for r in rows] == ["", "ready"]

    @pytest.mark.parametrize("text", [None, "{", "[]", '{"ready": null}', '{"ready": [{}]}'])
    def test_a_missing_or_broken_list_marks_nothing(self, day, text):
        day.row(1, "Acme")
        day.run()
        path = day.co / packets.PACKETS_JSON
        path.unlink() if text is None else path.write_text(text, encoding="utf-8")
        assert day.names() == []


def test_an_owners_board_fetches_through_the_guard(day, tmp_path):
    day.row(1, "Acme")
    (day.co / "data" / "applications.md").write_text(HEAD + "".join(day.rows), encoding="utf-8")
    packets.run(day.co, tmp_path, limit=1, owner=True, notify=False)
    assert day.how == {"hosted": True, "public_only": True}
