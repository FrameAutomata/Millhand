"""pipeline/packets.py: which roles are got ready each day, what they cost, and that
nothing sent or logged names one."""

import json
from types import SimpleNamespace

import pytest

from pipeline import applications, apply_kit, kit_files, notices, packets, role_select, search_config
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
    h = SimpleNamespace(co=co, rows=[], built=[], checked=[], gone=set(), broken=set(), too_long=set(), sent=sent, current=set(),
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
        if r["company"] in h.too_long:
            folder = kit_files.kit_dir(co_, _url(int(r["num"])), r["role"])
            folder.mkdir(parents=True, exist_ok=True)
            kit_files.write_kit_json(folder, {"resume_why": "spilled to 2 pages", "built_at": f"2026-12-01T{len(h.built):06d}"})
            return
        h.current.add(r["num"])
    monkeypatch.setattr(apply_kit, "build", build)
    monkeypatch.setattr(apply_kit, "would_spend", lambda co_, r, **_: r["num"] not in h.current)
    monkeypatch.setattr(features, "kit_gaps", lambda co_, hosted: [])

    def classify(jobs, url_of, **kw):
        for job in jobs:
            h.checked.append(job.company)
            yield job, "expired" if job.company in h.gone else "uncertain", "", ""
    monkeypatch.setattr(packets.screen, "classify_liveness_each", classify)
    monkeypatch.setenv(notices.WEBHOOK_ENV, HOOK)
    monkeypatch.setenv(notices.BOARD_URL_ENV, OWNER)
    monkeypatch.setattr(search_config, "ROOT", tmp_path)
    monkeypatch.setattr(applications, "DIR", tmp_path / "applications")
    for name in (packets.LIMIT_ENV, "APPLY_TAILOR_MIN_SCORE"):
        monkeypatch.delenv(name, raising=False)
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

    def test_resumes_that_never_fit_do_not_stop_the_others(self, day):
        """The AI did answer. With no limit they are all there is to build on most days."""
        for n in range(1, 6):
            day.row(n, f"Long {n}", 4.9 - n / 10)
            day.too_long.add(f"Long {n}")
        day.row(6, "Acme", 4.1)
        for new in (1, 0, 1):
            if day.sent and new:
                day.row(7, "Globex", 4.0)
            day.sent.clear()
            assert day.run(limit=packets.NO_LIMIT) == 0
            said = day.sent[0][1]["content"]
            assert "5 roles couldn't be got ready today. The next run tries again." in said and "New ones" not in said
            assert (", none of them new" in said) is not new
        assert day.names() == ["Acme", "Globex"]

    def test_when_nothing_it_writes_can_be_used_it_stops_as_well(self, day):
        """And each has its turn, so that a good one below them all is still found."""
        for n in range(1, 21):
            day.row(n, f"Long {n}", 4.9 - n / 100)
            day.too_long.add(f"Long {n}")
        tried = []
        for _ in range(4):
            day.built.clear()
            assert day.run() == 1 and len(day.built) == packets.MOST_WASTED
            tried += day.built
        assert len(set(tried)) == 20
        day.row(21, "Acme", 4.0)
        assert day.run() == 0 and day.names() == ["Acme"]

    def test_one_that_did_not_fit_once_keeps_its_turn(self, day):
        day.row(1, "Best", 4.8)
        day.row(2, "Acme")
        day.too_long.add("Best")
        day.run(limit=1)
        day.too_long.clear()
        day.rows[1] = day.rows[1].replace("Evaluated", "Applied")
        day.row(3, "Globex")
        day.run(limit=1)
        assert day.names() == ["Best"]

    def test_one_that_stays_on_the_list_is_not_said_to_be_missing(self, day):
        day.row(1, "Acme")
        day.run()
        day.current.clear()
        day.broken.add("Acme")
        day.run()
        assert day.names() == ["Acme"] and "couldn't be got ready" not in day.sent[-1][1]["content"]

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
        assert url == HOOK and body["content"] == ("1 role is ready to apply to by hand.\n1 role couldn't be got ready today. "
                                                   "The next run tries again.\nhttps://board.example/#ready")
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


class TestHowMuchIsKeptReady:
    def _main(self, day, monkeypatch, *args):
        """What `run` is asked for, with that on the command line."""
        asked = {}
        monkeypatch.setattr(packets, "run", lambda co, root, **how: asked.update(how) or 0)
        monkeypatch.setattr(packets.hosted, "load_board_dotenv", lambda root: None)
        assert packets.main(list(args)) == 0
        return asked["limit"], asked["min_score"], asked["per_employer"]

    def test_what_the_person_set_comes_before_the_servers_own_and_the_command_line_before_both(self, day, monkeypatch):
        assert packets.settings() == {"limit": 5, "min_score": 4.0, "per_employer": 2}
        assert self._main(day, monkeypatch) == (5, 4.0, 2)
        monkeypatch.setenv(packets.LIMIT_ENV, "8")
        assert packets.set_settings({"min_score": 4.2}) == {"limit": 8, "min_score": 4.2, "per_employer": 2}
        assert packets.set_settings({"limit": None}) == {"limit": None, "min_score": 4.2, "per_employer": 2}
        assert packets.set_settings({"per_employer": None})["per_employer"] is None
        assert self._main(day, monkeypatch) == (packets.NO_LIMIT, 4.2, packets.NO_LIMIT)
        assert self._main(day, monkeypatch, "--limit", "3", "--min-score", "4.5", "--per-employer", "1") == (3, 4.5, 1)
        assert self._main(day, monkeypatch, "--limit", "0", "--min-score", "1", "--per-employer", "0") == (
            packets.NO_LIMIT, 4.0, packets.NO_LIMIT)

    @pytest.mark.parametrize("env,limit", [("0", None), ("-1", None), ("12", 12), ("many", 5)])
    def test_the_servers_own_limit(self, day, monkeypatch, env, limit):
        monkeypatch.setenv(packets.LIMIT_ENV, env)
        assert packets.settings()["limit"] == limit

    @pytest.mark.parametrize("changes,says", [
        ({"limit": 0}, "from 1 to 500"), ({"limit": 501}, "from 1 to 500"), ({"limit": 2.5}, "from 1 to 500"), ({"limit": True}, "from 1 to 500"),
        ({"limit": ""}, "empty for no limit"), ({"min_score": None}, "from 4 to 5"), ({"min_score": 5.1}, "from 4 to 5"),
        ({"min_score": float("nan")}, "from 4 to 5"), ({"min_score": 3.9}, "Below 4 no résumé or cover letter"),
        ({"per_employer": 0}, "from 1 to 100"), ({"since": 1}, "out of date")])
    def test_what_will_not_do_is_refused_and_nothing_is_kept(self, day, changes, says):
        packets.set_settings({"limit": 7})
        with pytest.raises(applications.Refused, match=says):
            packets.set_settings({"per_employer": 3, **changes})
        assert packets.settings() == {"limit": 7, "min_score": 4.0, "per_employer": 2}

    @pytest.mark.parametrize("text", ["{", "[]", '{"limit": 0}', '{"min_score": "high"}', '{"other": 1}'])
    def test_what_cannot_be_read_is_as_if_it_was_not_set(self, day, text):
        applications.DIR.mkdir()
        (applications.DIR / packets.SETTINGS).write_text(text, encoding="utf-8")
        assert packets.settings() == {"limit": 5, "min_score": 4.0, "per_employer": 2}
        assert packets.set_settings({"limit": 9})["limit"] == 9

    def test_never_below_the_tailoring_line_which_may_have_moved_since(self, day, monkeypatch):
        packets.set_settings({"min_score": 4.1})
        monkeypatch.setenv("APPLY_TAILOR_MIN_SCORE", "4.4")
        assert packets.settings()["min_score"] == 4.4
        assert packets.set_settings({"limit": 9}) == {"limit": 9, "min_score": 4.4, "per_employer": 2}
        monkeypatch.setenv("APPLY_TAILOR_MIN_SCORE", "3.5")
        assert packets.settings()["min_score"] == 4.1

    def test_with_no_limit_every_role_from_that_score_on(self, day):
        for n in range(1, 31):
            day.row(n, f"Co {n}", 4.4 if n < 13 else 4.2 if n < 21 else 4.1)
        day.run(limit=packets.NO_LIMIT, min_score=4.2)
        assert len(day.built) == 20 and set(day.names()) == {f"Co {n}" for n in range(1, 21)}
        assert "20 roles are ready to apply to by hand." in day.sent[0][1]["content"]
        assert day.run(limit=packets.NO_LIMIT, min_score=4.2) == 0 and len(day.built) == 20

    @pytest.mark.parametrize("most,ready", [(1, 1), (3, 3), (packets.NO_LIMIT, 5)])
    def test_how_many_at_one_employer(self, day, most, ready):
        for n in range(1, 6):
            day.row(n, "Acme", role=f"Analyst {n}")
        day.run(limit=packets.NO_LIMIT, per_employer=most)
        assert len(day.names()) == ready


class TestARunThatTakesLong:
    @pytest.fixture
    def slow(self, day, monkeypatch):
        """Each kit takes 40 minutes."""
        clock, build = SimpleNamespace(now=1000.0), apply_kit.build
        monkeypatch.setattr(packets.time, "monotonic", lambda: clock.now)

        def slowly(co, root, row, **how):
            build(co, root, row, **how)
            clock.now += 2400
        monkeypatch.setattr(apply_kit, "build", slowly)
        for n in range(1, 8):
            day.row(n, f"Co {n}", 4.9 - n / 10)
        return day

    def test_it_stops_in_time_and_the_next_one_carries_on(self, slow, capsys):
        for built, new, more in ((4, 4, True), (7, 3, False), (7, 0, False)):
            slow.sent.clear()
            assert slow.run(limit=packets.NO_LIMIT) == 0
            assert len(slow.built) == built and slow.names() == [f"Co {n}" for n in range(1, built + 1)]
            assert ("There wasn't time today for all of them. The next run carries on." in slow.sent[0][1]["content"]) is more
            out = capsys.readouterr().out
            assert f"{built} ready ({new} new)" in out and ("ran out of time" in out) is more

    def test_one_it_had_no_time_to_do_again_stays(self, slow):
        slow.run(limit=packets.NO_LIMIT)
        slow.run(limit=packets.NO_LIMIT)
        slow.current.clear()                     # a new résumé
        slow.run(limit=packets.NO_LIMIT)
        assert len(slow.built) == 11 and len(slow.names()) == 7
        assert "7 roles are ready" in slow.sent[-1][1]["content"] and "The next run carries on" in slow.sent[-1][1]["content"]

    def test_a_limit_that_is_reached_in_time_leaves_nothing_over(self, slow):
        slow.run(limit=3)
        assert len(slow.names()) == 3 and "carries on" not in slow.sent[0][1]["content"]

    def test_what_is_done_is_on_the_board_at_once_and_one_cut_short_loses_nothing(self, day, monkeypatch):
        for n in range(1, 7):
            day.row(n, f"Co {n}", 4.9 - n / 10)
        day.run(limit=2)
        last, seen, build = json.loads((day.co / packets.PACKETS_JSON).read_text()), [], apply_kit.build
        day.rows.pop(1)                          # Co 2 is gone

        def killed(co, root, row, **how):
            seen.append(day.names())
            if row["company"] == "Co 5":
                raise KeyboardInterrupt
            build(co, root, row, **how)
        monkeypatch.setattr(apply_kit, "build", killed)
        with pytest.raises(KeyboardInterrupt):
            day.run(limit=packets.NO_LIMIT)
        assert seen == [["Co 1"], ["Co 1", "Co 3"], ["Co 1", "Co 3", "Co 4"]]
        now = json.loads((day.co / packets.PACKETS_JSON).read_text())
        assert len(now["ready"]) == 3 and now["ready"][0] == last["ready"][0] and now["failed"] == {} and now["unbuilt"] == []
        with pytest.raises(KeyboardInterrupt):
            day.run(limit=packets.NO_LIMIT)
        monkeypatch.setattr(apply_kit, "build", build)
        day.run(limit=packets.NO_LIMIT)          # nobody was told of the two the others got ready
        assert day.sent[-1][1]["content"].startswith("5 roles are ready to apply to by hand, 4 of them new.")
        day.run(limit=packets.NO_LIMIT)
        assert day.sent[-1][1]["content"].startswith("5 roles are ready to apply to by hand, none of them new.")

    def test_the_last_lists_roles_stay_on_it_until_their_turn(self, day, monkeypatch):
        for n in range(1, 4):
            day.row(n, f"Co {n}", 4.5 - n / 10)
        day.run()
        day.row(4, "Best", 4.8)
        seen, closed = [], packets._closed
        monkeypatch.setattr(packets, "_closed", lambda co, job: seen.append(day.names()) or closed(co, job))
        day.gone.add("Co 2")
        day.run()
        assert seen[1] == ["Co 1", "Co 2", "Co 3", "Best"] and day.names() == ["Co 1", "Co 3", "Best"]


def test_an_owners_board_fetches_through_the_guard(day, tmp_path):
    day.row(1, "Acme")
    (day.co / "data" / "applications.md").write_text(HEAD + "".join(day.rows), encoding="utf-8")
    packets.run(day.co, tmp_path, limit=1, owner=True, notify=False)
    assert day.how == {"hosted": True, "public_only": True, "check": False}
