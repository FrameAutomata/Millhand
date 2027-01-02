"""Auto (pipeline/auto_apply.py): what may go without a tap, everything that stops it, and
when. Each stop starts from an application that would go and changes one thing, and is
also put to the whole path through `apply_form.send`. The board and the stand-in for the
form filler are tests/test_daily_applications.py's."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from pipeline import (application_card, applications, apply_form, auto_apply, employer_posting, form_answers, form_runner, notices, packets,
                      usual_answers)
from pipeline.applications import APPLIED, APPROVED, BY_HAND, OPEN, READY, UNCONFIRMED, Refused
from pipeline.app import data, reset
from tests.test_apply_form import NAME, RESUME, WHY, desk, q  # noqa: F401 - a fixture
from tests.test_daily_applications import JD_AGREE, ON, WORK, _answer, _approve, _link, daily  # noqa: F401 - a fixture

NOON = datetime(2026, 12, 1, 12, 0).astimezone()
REPORT = """# Evaluation

## Machine Summary
```yaml
final_decision: "%s"
hard_stops: %s
```
"""
OLD_BOARD_NAMES = {"company": "Globex Labs", "role": "Sr. Data Engineer", "about": {"company": "Globex", "title": "Senior Data Engineer"}}


@pytest.fixture
def auto(daily, monkeypatch):  # noqa: F811
    """That board with Auto on: no time to look first, unless a test sets one. `clock[0]`
    is the time, `ready()` a role whose application is ready to go by itself, `tick()` what
    the board's server does each minute, and `told` what Discord was sent by it."""
    own = daily.desk.tmp / "own.pdf"
    own.write_bytes(b"%PDF Pat's own")
    (daily.co / "reports").mkdir(exist_ok=True)
    for n in range(1, 61):
        (daily.co / "reports" / f"{n}-x.md").write_text(REPORT % ("Apply", "[]"), encoding="utf-8")
    monkeypatch.setenv("RESUME_PATH", str(own))
    clock, told = [NOON], []
    monkeypatch.setattr(applications, "_now", lambda: clock[0])
    monkeypatch.setattr(auto_apply, "_not_taken", None)
    a = SimpleNamespace(d=daily, co=daily.co, own=own, clock=clock, told=told, taken=True, patch=monkeypatch)
    a.on = lambda **changes: applications.set_auto({"on": True, "hold_minutes": 0, "min_score": 4, **changes})
    a.on()

    def send(text, urlopen=None):
        told.append(text)
        return a.taken

    def ready(n=1, *questions, **how):
        form = daily.role(n, None, *questions, **how)
        daily.run()
        return form

    def refused(n=1):
        """What `refuse` says of it now, or ""."""
        try:
            auto_apply.refuse(a.co, daily.app(n))
        except Refused as exc:
            return str(exc)
        return ""

    def go(n=1, meanwhile=lambda: None, code=None, app=None):
        """Give it its yes and send it, as the server does. `meanwhile` happens as the form
        is being filled in, just before it would go."""
        app = app or auto_apply.say_yes(a.co, f"greenhouse-{n}")
        run = apply_form._run

        def slow(app, mode, *, ready=None, **job):
            def last(event):
                meanwhile()
                ready(event)
            return run(app, mode, ready=last, **job)
        monkeypatch.setattr(apply_form, "_run", slow)
        try:
            return apply_form.send(a.co, app["id"], last_look=auto_apply.refuse, code=code)
        except Refused as exc:
            return str(exc)
        finally:
            monkeypatch.setattr(apply_form, "_run", run)

    def tick():
        with monkeypatch.context() as m:
            m.setattr(notices, "send", send)
            settings = applications.auto()
            said = auto_apply.say_holds(a.co, settings)
            app, wrong = auto_apply.next_one(a.co, settings)
            if app:
                go(app["id"].split("-")[1])
                notices.after_sending(a.co, app["id"])
            return app and app["id"], said or wrong

    def later(**time):
        clock[0] += timedelta(**time)

    def edit(old, new):
        text = daily.desk.tracker.read_text(encoding="utf-8")
        assert old in text
        daily.desk.tracker.write_text(text.replace(old, new), encoding="utf-8")
    a.ready, a.refused, a.go, a.tick, a.later, a.edit = ready, refused, go, tick, later, edit
    return a


# ── the settings ─────────────────────────────────────────────────────────────

def test_it_is_off_until_the_person_switches_it_on():
    assert applications.auto() == {"on": False, "since": "", "hold_minutes": 120, "per_day": 3, "per_week": 10,
                                   "min_score": 4.5, "hours": [9, 21], "ai_writing": False, "ai_since": "", "never": []}
    assert not (applications.DIR / applications.AUTO).exists()


@pytest.mark.parametrize("name,values", [
    ("on", [1, "true", None]), ("hold_minutes", [-1, 10081, 5.5, "5", True]), ("per_day", [-1, 51, 2.5, "3", True]),
    ("per_week", [-1, 201, None]), ("min_score", [-0.1, 5.1, "4", True, float("nan")]),
    ("hours", [[21, 9], [9, 9], [9], [9, 25], [-1, 9], [9.5, 12], "9-21", [9, 12, 15]]),
    ("never", ["Globex", [7], ["x" * 101], [f"Co {n}" for n in range(201)], ["-"], [["Globex"]]]),
    ("ai_writing", [1, "true", None]), ("since", ["mine"]), ("ai_since", ["mine"]), ("per_month", [3])])
def test_what_will_not_do_is_refused_and_nothing_is_kept(name, values):
    before = applications.set_auto({"on": True, "per_day": 2})
    for value in values:
        with pytest.raises(Refused):
            applications.set_auto({"per_week": 5, name: value})
        assert applications.auto() == before
    if name in before and name not in applications.STAMPS:       # nor when it was put there by hand
        for value in values:
            applications._write(applications.DIR / applications.AUTO, {**before, name: value})
            with pytest.raises(Refused, match="nothing is sent, by Auto or by you"):
                applications.auto()


def test_the_names_are_trimmed_and_the_ends_of_each_range_will_do():
    kept = applications.set_auto({"never": [" Globex ", "", "Hooli", "Globex"], "hours": [0, 24], "min_score": 5, "hold_minutes": 10080,
                                  "per_day": 0, "per_week": 200})
    assert kept == applications.auto() and kept["never"] == ["Globex", "Hooli"] and kept["hours"] == [0, 24]


def test_each_switching_on_has_a_name_of_its_own():
    first = applications.set_auto({"on": True})["since"]
    assert first and applications.set_auto({"on": True, "per_day": 1})["since"] == first      # it was on
    applications.set_auto({"on": False})
    second = applications.set_auto({"on": True})["since"]
    applications.stop()
    assert applications.auto()["since"] == second
    applications.resume()
    third = applications.auto()["since"]
    assert len({first, second, third}) == 3 and not applications.stopped()
    applications.resume()                        # they were not stopped
    assert applications.auto()["since"] == third


def test_on_in_the_file_with_no_switching_on_is_off(auto):
    """Put there by hand, or in a file from a backup: what was ready long ago would go."""
    form = auto.ready()
    applications.set_auto({"on": False})
    path = applications.DIR / applications.AUTO
    path.write_text(path.read_text(encoding="utf-8").replace('"on": false', '"on": true'), encoding="utf-8")
    assert applications.auto()["on"] is False
    auto.tick()
    assert form.sent == 0 and applications.set_auto({"on": True})["since"]


def test_applications_stay_stopped_when_the_settings_cannot_be_read(auto):
    """Else what was got ready before the stop would go after it."""
    applications.stop()
    (applications.DIR / applications.AUTO).write_text("{", encoding="utf-8")
    with pytest.raises(Refused):
        applications.resume()
    assert applications.stopped()


def test_a_name_added_there_counts_for_everything_whether_or_not_auto_is_on(auto):
    form = auto.ready()
    applications.set_auto({"on": False, "never": ["Co 1"]})
    assert apply_form.read_rules().never == ("Initech", "Co 1")
    app = auto.d.app(1)
    applications.approve(app, applications.digest(app))
    with pytest.raises(Refused, match="never-apply"):
        apply_form.send(auto.co, app["id"])
    auto.d.role(2, "Hooli")
    applications.set_auto({"never": ["Co 1", "Hooli"]})
    auto.d.run()
    assert form.sent == 0 and applications.names() == ["greenhouse-1"] and auto.d.by_hand() == []


def test_settings_that_cannot_be_read_stop_a_yes_of_the_persons_own_too(auto):
    form = auto.ready()
    _approve(auto.d, 1)
    (applications.DIR / applications.AUTO).write_text("{", encoding="utf-8")
    with pytest.raises(Refused, match="Auto's settings"):
        apply_form.send(auto.co, "greenhouse-1")
    said = auto.d.run()
    assert said[0] == "Your settings for Auto can't be read, so nothing was got ready today. The log says why.\nhttps://board.example/#ready"
    assert form.sent == 0 and auto.d.code == 1


@pytest.mark.parametrize("said,on,does", [("", True, True), ("", False, False), ("  prepare: true\n", False, True),
                                          ("  prepare: false\n", True, False)])
def test_auto_has_the_daily_run_fill_in_forms_unless_a_config_says_not_to(auto, said, on, does):
    auto.d.desk.settings.write_text(ON.replace("  prepare: true\n", said), encoding="utf-8")
    applications.set_auto({"on": on})
    assert apply_form.prepares() is does
    form = auto.ready()
    assert bool(form.runs) is does


def test_the_last_days_are_counted_with_today(auto):
    for n, days in enumerate((0, 1, 6, 7), 1):
        app = {**applications.new(f"greenhouse-{n}"), "url": "x"}
        applications.save(app, READY)
        (applications.folder(app["id"]) / applications.SENT).write_text(
            (NOON - timedelta(days=days)).isoformat(timespec="seconds"), encoding="utf-8")
    assert [applications.sent_in(n) for n in (1, 2, 7, 8)] == [1, 2, 3, 4] and applications.sent_today() == 1
    (applications.folder("greenhouse-4") / applications.SENT).write_text("", encoding="utf-8")    # nobody knows when
    assert applications.sent_today() == 2 and applications.sent_in(7) == 4


def test_a_clock_set_back_forgets_nothing_that_was_sent(auto):
    auto.ready()
    auto.go()
    auto.later(days=-1)
    assert applications.sent_today() == applications.sent_in(7) == 1


def test_what_was_sent_with_the_clock_far_ahead_uses_up_no_day(auto):
    auto.ready()
    _sent_already(-60, -61, -62)(auto)
    assert applications.sent_today() == applications.sent_in(7) == 0 and auto.refused() == ""


def test_stop_pressed_in_a_terminal_as_it_is_about_to_go_stops_it(auto):
    """`changing` holds up no other process."""
    form = auto.ready()
    full = applications.refuse_if_full

    def then_stopped(per_day):
        full(per_day)
        if applications.load("greenhouse-1")["state"] == applications.APPROVED:
            (applications.DIR / applications.STOP).touch()
    auto.patch.setattr(applications, "refuse_if_full", then_stopped)
    assert "stopped" in auto.go() and form.sent == 0
    assert not applications.sent_at("greenhouse-1") and not (applications.folder("greenhouse-1") / applications.SENT).exists()
    assert auto.d.app(1)["state"] == READY


def test_starting_over_switches_it_off_and_forgets_nothing_that_was_sent(auto):
    auto.ready()
    auto.go()
    reset.reset_job_search(auto.co, auto.d.desk.tmp, auto.d.desk.tmp / "ui", auto.d.desk.tmp / "backup")
    assert not applications.auto()["on"] and applications.sent_at("greenhouse-1")


def test_starting_over_leaves_a_board_that_never_had_it_alone(auto):
    (applications.DIR / applications.AUTO).unlink()
    reset.reset_job_search(auto.co, auto.d.desk.tmp, auto.d.desk.tmp / "ui", auto.d.desk.tmp / "backup")
    assert not (applications.DIR / applications.AUTO).exists()
    (applications.DIR / applications.AUTO).write_text("{", encoding="utf-8")                  # nothing goes as it is
    assert not reset.reset_job_search(auto.co, auto.d.desk.tmp, auto.d.desk.tmp / "ui", auto.d.desk.tmp / "backup")["failed"]


# ── one that goes ────────────────────────────────────────────────────────────

def test_one_that_needs_nobody_goes_by_itself(auto):
    form = auto.ready()
    app = auto.d.app(1)
    assert app["state"] == READY and app["auto"] == applications.auto()["since"] and auto.d.built == []
    assert [(f["name"], f["ai"]) for f in app["files"].values()] == [("Pat Doe - Resume.pdf", False)]
    assert (applications.folder(app["id"]) / app["files"]["resume"]["path"]).read_bytes() == auto.own.read_bytes()
    assert auto_apply.outlook(auto.co, app, auto.d.row(1)) == {      # no sooner: they are looking at it
        "goes": (NOON + auto_apply.LOOKING).isoformat(timespec="seconds"), "why": "", "later": False}
    assert auto.tick() == ("greenhouse-1", "")
    app = auto.d.app(1)
    assert (app["state"], app["by"], form.sent) == (APPLIED, "auto", 1) and auto.d.row(1)["status"] == "Applied"
    assert [h.get("by") for h in app["history"] if h["state"] == APPROVED] == ["auto"]
    assert auto.told == [f"{notices.WENT}\n{_link(app)}"]
    assert auto.tick() == (None, "") and form.sent == 1
    assert auto.d.run() == []                    # and it isn't said again


def test_a_tap_is_the_persons_own_yes_and_says_nothing_of_auto(auto):
    auto.ready()
    app = _approve(auto.d, 1)
    apply_form.send(auto.co, app["id"])
    app = auto.d.app(1)
    assert app["state"] == APPLIED and "by" not in app and not any("by" in h for h in app["history"])
    assert notices.about(app) == ("", "")


def test_a_tap_after_autos_yes_was_taken_back_is_theirs(auto):
    auto.ready()
    auto.go(meanwhile=lambda: applications.stop())
    applications.resume()
    assert auto.d.app(1)["by"] == "auto" and auto.d.app(1)["state"] == READY
    assert "by" not in _approve(auto.d, 1)


# ── what stops one ───────────────────────────────────────────────────────────

def _pressed_stop():
    (applications.DIR / applications.STOP).touch()


def _changed_on_the_disk():
    path = applications.folder("greenhouse-1") / applications.RECORD
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "rev": 99}), encoding="utf-8")


@pytest.mark.parametrize("meanwhile,says", [(_pressed_stop, "stopped"), (_changed_on_the_disk, "changed in another window")])
def test_what_another_process_does_once_sent_is_there_still_stops_it(auto, meanwhile, says):
    """The very last moment, and it doesn't count as sent then."""
    form, on_disk, seen = auto.ready(), applications._on_disk, []

    def then(folder):
        on_disk(folder)
        if not seen and (applications.folder("greenhouse-1") / applications.SENT).exists():
            seen.append(meanwhile())
    auto.patch.setattr(applications, "_on_disk", then)
    said = auto.go()
    assert seen and form.sent == 0 and says in str(said)
    assert not applications.sent_at("greenhouse-1") and applications.sent_today() == 0


def _record(**changes):
    def change(a):
        app = a.d.app(1)
        applications.save({**app, **changes})
    return change


def _settings(**changes):
    return lambda a: applications.set_auto(changes)


def _config(old, new):
    def change(a):
        path = a.d.desk.settings
        path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    return change


def _write(path, text):
    return lambda a: path(a).write_text(text, encoding="utf-8")


def _sent_already(*days):
    def change(a):
        for n, ago in enumerate(days, 90):
            applications.save({**applications.new(f"greenhouse-{n}"), "company": f"Old {n}", "role": "Analyst"}, APPLIED)
            (applications.folder(f"greenhouse-{n}") / applications.SENT).write_text(
                (a.clock[0] - timedelta(days=ago)).isoformat(timespec="seconds"), encoding="utf-8")
    return change


def _kept_another(a):
    other = {**applications.new("greenhouse-99"), "company": "Co 1, Inc.", "role": "Data Engineer", "yours": True}
    applications.save(other, OPEN)


def _again(a):
    applications.set_auto({"on": False})
    applications.set_auto({"on": True})


def _stop_and_resume(a):
    applications.stop()
    applications.resume()


def _far(a):
    a.patch.setattr(data, "commutable_area", lambda *_: ["Dallas, TX"])
    a.edit("jobs/1 |", "jobs/1 — Work location: On-site Chicago, IL |")


def _twin(status, note=""):
    """The same job on another row of the board."""
    def change(a):
        a.d.role(2, "Co 1", url="https://www.linkedin.com/jobs/view/4000000001", status=status)
        a.edit("view/4000000001 |", f"view/4000000001{note} |")
    return change


def _same_form(status):
    """The same form on a row that names the job otherwise."""
    return lambda a: a.d.role(2, "Another Name", url="https://boards.greenhouse.io/co1/jobs/1?gh_src=abc", title="Analyst", status=status)


def _same_form_by_its_kit(status):
    """That row was found on a job board, and its kit knows the employer's form."""
    def change(a):
        a.d.role(2, "Another Name", url="https://www.linkedin.com/jobs/view/4000000002", title="Analyst", status=status)
        employer_posting._save(a.co, apply_form.job_for_row(a.d.row(2)), employer_posting.Posting(
            employer_posting.CONFIRMED, url=a.d.app(1)["url"], checked="2026-12-01T00:00:00+00:00"))
    return change


def _evaluation(decision, stops="[]", more=""):
    def change(a):
        (a.co / "reports" / "1-x.md").write_text((REPORT % (decision, stops)).replace("```\n", more + "```\n") if more else REPORT % (
            decision, stops), encoding="utf-8")
    return change


def _no_stops(line=""):
    """An evaluation that says Apply, with this where its list of hard stops belongs."""
    return lambda a: (a.co / "reports" / "1-x.md").write_text((REPORT % ("Apply", "[]")).replace("hard_stops: []\n", line), encoding="utf-8")


def _closed(a):
    a.patch.setattr(auto_apply.apply_kit, "_employer", lambda co, job: {"closed": True})


STOPS = {
    "switched off": (_settings(on=False), "switched off"),
    "stopped": (lambda a: applications.stop(), "stopped"),
    "their own": (lambda a: applications.keep_back(a.d.app(1)), "kept this one for yourself"),
    "another of theirs": (_kept_another, "another application for this job"),
    "switched off and on": (_again, "before Auto was last switched on"),
    "stopped and resumed": (_stop_and_resume, "before Auto was last switched on"),
    "no stamp": (_record(auto=""), "wasn't got ready to go by itself"),
    "tried before": (_record(tries=["2026-11-01T10:00:00+00:00"]), "wasn't got ready to go by itself"),
    "the day's limit": (_sent_already(0, 0, 0), "most in a day is 3"),
    "a day's limit of none": (_settings(per_day=0), "most in a day is 0"),
    "the config's limit": (_config("  prepare", "  per_day: 0\n  prepare"), "most in a day is 0"),
    "the week's limit": (_sent_already(*[1, 2, 3, 4, 6] * 2), "last 7 days, and the most is 10"),
    "a higher line": (_settings(min_score=4.5), "score is under 4.5"),
    "a lower score": (lambda a: a.edit("4.4/5", "3.9/5"), "score is under 4"),
    "no score": (lambda a: a.edit("4.4/5", "N/A"), "score is under 4"),
    "a decision to skip": (lambda a: a.edit("jobs/1 |", "jobs/1 — Decision: Skip |"), "says to skip"),
    "out of area": (_far, "outside the places you search"),
    "marked Applied": (lambda a: a.d.role(1, status="Applied"), "shows this role as Applied"),
    "off the board": (lambda a: a.d.role(1, "Co 1", url="https://careers.example/1"), "no roles for this posting"),
    "never-apply": (_config("[Initech]", "[Initech, Co 1]"), "never-apply"),
    "never, on the panel": (_settings(never=["Co 1"]), "never-apply"),
    "hidden check": (_config("hidden_check: send", "hidden_check: stop"), "checks for bots"),
    "applied to elsewhere": (_twin("Applied"), "already applied"),
    "skipped elsewhere": (_twin("SKIP"), "skipped this job on another row"),
    "discarded elsewhere": (_twin("Discarded"), "skipped this job on another row"),
    "skipped by its form": (_same_form("SKIP"), "skipped this job on another row"),
    "discarded by its form": (_same_form("Discarded"), "skipped this job on another row"),
    "out of area by its form": (lambda a: (_same_form("Evaluated")(a), a.patch.setattr(data, "commutable_area", lambda *_: ["Dallas, TX"]),
                                           a.edit("gh_src=abc |", "gh_src=abc — Work location: On-site Chicago, IL |")), "outside the places you search"),
    "skipped by its kit's form": (_same_form_by_its_kit("SKIP"), "skipped this job on another row"),
    "never, with its Inc.": (_settings(never=["Co 1, Inc."]), "never-apply"),
    "it may be far away": (lambda a: a.edit("jobs/1 |", "jobs/1 — Work location: On-site London |"), "you can work where it is: Dallas, TX; London."),
    "a suspicious posting": (_evaluation("Apply", more='legitimacy_tier: "Suspicious"\n'), "finds the posting suspicious"),
    "suspicious at its top": (lambda a: _write(lambda a: a.co / "reports" / "1-x.md", (REPORT % ("Apply", "[]")).replace(
        "# Evaluation\n", "# Evaluation\n\n**Legitimacy:** Suspicious\n"))(a), "finds the posting suspicious"),
    "no word of hard stops": (_no_stops(), "It can't be read in its evaluation"),
    "hard stops that aren't YAML": (_no_stops('hard_stops:\n  - "Clearance" required, the candidate has none\n'), "It can't be read in its evaluation"),
    "hard stops that are no list": (_no_stops("hard_stops:\n  licence: RN\n"), "It can't be read in its evaluation"),
    "only worth considering": (_evaluation("Consider"), "says “Consider”, not “Apply”"),
    "a hard stop": (_evaluation("Apply", '["Needs a clearance"]'), "may rule it out: Needs a clearance"),
    "skipped with no mark": (_evaluation("Skip"), "says “Skip”, not “Apply”"),
    "no evaluation here": (lambda a: (a.co / "reports" / "1-x.md").unlink(), "isn't on this board"),
    "a posting that closed": (_closed, "posting has closed"),
    "a name that changed": (lambda a: _write(lambda a: a.co / "config" / "profile.yml", (a.co / "config" / "profile.yml").read_text(
        encoding="utf-8").replace("Pat Doe", "Sam Doe"))(a), "changed since it was filled in"),
    "another résumé": (lambda a: a.own.write_bytes(b"%PDF another"), "changed since it was filled in"),
    "no résumé": (lambda a: a.own.unlink(), "changed since it was filled in"),
    "the hour": (lambda a: a.later(hours=9), "on Wednesday 2 December at about 09:00"),
    "time to look first": (_settings(hold_minutes=30), "Discord hasn't taken the message"),
}


@pytest.mark.parametrize("name", STOPS)
def test_each_of_these_stops_it(auto, name):
    """Asked when it would be picked and given its yes, and again as it is about to go."""
    change, says = STOPS[name]
    form = auto.ready()
    assert auto.refused() == ""
    before = {p: p.read_bytes() for p in applications.folder("greenhouse-1").iterdir()}
    app = auto_apply.say_yes(auto.co, "greenhouse-1")
    applications.withdraw(app)                   # as if it hadn't been asked
    applications._write(applications.folder("greenhouse-1") / applications.RECORD, json.loads(before[
        applications.folder("greenhouse-1") / applications.RECORD]))
    change(auto)
    assert says in auto.refused()
    assert auto_apply.next_one(auto.co, applications.auto())[0] is None
    with pytest.raises(Refused):
        auto_apply.say_yes(auto.co, "greenhouse-1")
    assert form.sent == 0 and not applications.sent_at("greenhouse-1")


@pytest.mark.parametrize("name", STOPS)
def test_each_of_these_stops_it_at_the_last_moment(auto, name):
    form = auto.ready()
    said = auto.go(meanwhile=lambda: STOPS[name][0](auto))
    assert isinstance(said, str) and form.modes()[-1] == "send"
    assert form.sent == 0 and not applications.sent_at("greenhouse-1") and auto.d.app(1)["state"] == READY


def test_and_nothing_else_does(auto):
    form = auto.ready()
    _evaluation("Apply", more='legitimacy_tier: "Proceed with Caution"\n')(auto)
    _twin("Discarded", " — Closed 2026-11-30 (liveness re-check: gone)")(auto)       # the other board's copy, which closed
    assert auto.go()["state"] == APPLIED and form.sent == 1


REMOTE_ONLY, NOWHERE = "searches:\n  - {name: remote, location: United States, is_remote: true}\n", ""
HERE = 'searches:\n  - {name: here, location: "%s", distance: 25}\n'
MONTREAL, BERLIN = (HERE.replace("distance", f"country_indeed: {country}, distance") % town for country, town in (
    ("Canada", "Montreal, QC"), ("Germany", "Berlin")))


@pytest.mark.parametrize("mark,place,searches,sure", [
    ("", "Dallas, TX", None, True), ("On-site Dallas, TX", "Dallas, TX", None, True), ("Remote", "United States", None, True),
    ("Remote", "", None, True), ("Hybrid Dallas, TX", "", None, True), ("Remote", "Remote", REMOTE_ONLY, True),
    ("Remote", "London, UK", None, False), ("Remote", "London, UK", REMOTE_ONLY, False),
    ("", "", None, False), ("", "Chicago, IL", None, False), ("", "London, UK", None, False), ("On-site London", "", None, False),
    ("Hybrid Chicago", "Dallas, TX", None, False), ("On-site Dallas, TX", "Chicago, IL", None, False),
    ("On-site Chicago, IL", "Chicago, IL", REMOTE_ONLY, False), ("On-site Dallas, TX", "Dallas, TX", NOWHERE, False),
    # A remote job abroad, or one that may be, by the form or by the evaluation.
    *[("Remote", place, None, False) for place in (
        "London", "Toronto", "Toronto, ON", "Berlin", "Bengaluru", "EMEA", "Remote (Europe)", "Remote in Germany", "London (Remote)",
        "Remote, Ontario", "Canada", "Cologne", "Kent", "Georgia", "Remote - Ohio", "Ohio, United States", "New York")],
    # A word beside the place that some village is called too, or a region abroad that is.
    *[("Remote", place, None, False) for place in (
        "London, UK (Remote-Friendly)", "Remote-Friendly (London, UK)", "Canada - West", "UK - North", "Asia/Pacific", "London (Enterprise)",
        "Yorkshire", "Brandenburg", "Andalusia", "Remote-Friendly, Germany")],
    # A state they don't search, however it is put beside the country.
    *[("Remote", place, None, False) for place in (
        "United States - Ohio", "Remote - US (Ohio)", "Remote - US: California", "US-Remote (CA, NY, WA only)", "Remote - US - New York")],
    ("Remote Toronto, ON", "Remote", None, False), ("Remote Germany", "", None, False), ("", "Remote - London", REMOTE_ONLY, False),
    # At home, however it is said, and one of several places will do.
    *[("Remote", place, None, True) for place in (
        "US-Remote", "Remote - US", "Remote-Friendly, United States", "Chicago", "Hybrid - Seattle", "San Francisco, CA", "New York, NY",
        "Texas", "Remote - Texas, United States", "Remote, Canada; Remote, United States", "London; United States", "CA, CO, NY, TX",
        "Remote-Friendly, United States", "Remote-Friendly", "Dallas", "Remote - US: Texas", "Remote - US (San Francisco, CA)", "US/Canada",
        "New York, NY or remote")],
    # The place in reach has to be the one that is certain, and an office isn't in reach of a remote search.
    ("On-site Dublin", "Dublin; New York, NY", HERE % "Columbus, OH", False), ("", "Dublin; New York, NY", HERE % "Columbus, OH", False),
    ("Hybrid", "Vancouver; Seattle, WA", HERE % "Portland, OR", False), ("Hybrid", "Cambridge; San Francisco, CA", HERE % "Boston, MA", False),
    ("On-site", "Remote - US", REMOTE_ONLY, False), ("", "Remote - US", REMOTE_ONLY, True), ("", "Remote - US: Select locations", REMOTE_ONLY, False),
    ("On-site", "Plano, TX; New York, NY", None, True), ("On-site Dallas, TX", "Dallas; New York, NY", None, True), ("", "Dallas", None, True),
    ("Remote", "Remote-Friendly, Germany", BERLIN, True), ("Remote", "Remote - Quebec, Canada", MONTREAL, True), ("Remote", "Montreal", MONTREAL, True),
    *(("Remote", town, HERE.replace("distance", f"country_indeed: {land}, distance") % town, False) for town, land in (("Bangalore", "India"), ("Copenhagen", "Denmark"))),
    ("Remote", "Canada - Remote (ON, AB, BC, or NS Only)", MONTREAL, False), ("Remote", "Chicago", MONTREAL, False),
    # On site in a town of a familiar name.
    ("On-site London", "London", HERE % "United States", False), ("On-site Berlin", "Berlin", HERE % "United States", False),
    ("On-site Dublin", "Dublin", HERE % "Columbus, OH", False), ("On-site Vancouver, BC", "Vancouver", HERE % "Portland, OR", False),
    ("On-site Cambridge, MA", "Cambridge", HERE % "Boston, MA", True), ("On-site Dallas, TX", "Dallas; London", None, True)])
def test_it_is_certain_that_they_can_work_there(auto, mark, place, searches, sure):
    if searches is not None:
        auto.d.desk.settings.write_text(searches + "filter: {never_apply: []}\n", encoding="utf-8")
    why = auto_apply.unsure_of_place({"about": {"place": place}}, {"notes": f"https://a.example/1 — Work location: {mark}" if mark else ""})
    assert (why == "") is sure, why


@pytest.mark.parametrize("change", [_evaluation("Consider"), lambda a: a.edit("jobs/1 |", "jobs/1 — Work location: On-site London |")])
def test_a_role_to_decide_on_gets_its_kit_and_waits(auto, change):
    form = auto.d.role(1, None)
    change(auto)
    assert auto.d.run()[0].startswith("1 application is waiting for you.")
    app = auto.d.app(1)
    assert app["kit"] and not app["auto"] and auto.d.built == ["Co 1"]
    auto.tick()
    assert form.sent == 0


@pytest.mark.parametrize("name", ["a lower score", "a decision to skip", "the week's limit", "the hour", "switched off", "switched off and on"])
def test_the_persons_own_yes_is_not_held_to_autos_rules(auto, name):
    form = auto.ready()
    STOPS[name][0](auto)
    _approve(auto.d, 1)
    assert apply_form.send(auto.co, "greenhouse-1")["state"] == APPLIED and form.sent == 1


@pytest.mark.parametrize("files", [{"ai": True}, {}])
def test_a_file_an_ai_may_have_written_waits_for_them(auto, files):
    """One from before `ai` was kept says nothing, and is read as the AI's."""
    auto.ready()
    app = auto.d.app(1)
    app["files"]["resume"].pop("ai")
    app["files"]["resume"].update(files)
    assert "written by AI" in auto_apply.why_not(auto.co, app, auto.d.row(1), applications.auto())


def test_the_kits_own_files_say_who_wrote_them(auto):
    auto.on(min_score=5)                         # so that this one is for the person
    auto.ready()
    app = auto.d.app(1)
    assert app["auto"] == "" and app["files"]["resume"]["ai"] is True
    assert "wasn't got ready" in auto.refused()


# ── given up on ──────────────────────────────────────────────────────────────

def _ended(auto, *whys, by="auto", state=READY, hours=1):
    """The record as it would be had Auto's yes ended like that so many times, an hour apart."""
    app = auto.d.app(1)
    at = auto.clock[0] - timedelta(hours=hours * len(whys))
    for why in whys:
        app["history"] += [{"at": at.isoformat(timespec="seconds"), "state": APPROVED, "why": "", **({"by": by} if by else {})},
                           {"at": at.isoformat(timespec="seconds"), "state": state, "why": why}]
        at += timedelta(hours=hours)
    applications.save(app)


@pytest.mark.parametrize("why", ["The form took too long. Nothing was sent. Try again.", "It didn't go by itself.",
                                 "It was stopped before it was sent."])
def test_one_that_did_not_go_is_tried_once_more_the_next_day_and_no_more(auto, why):
    auto.ready()
    _ended(auto, why)
    assert "tried and didn't go" in auto.refused()
    auto.later(days=1)
    assert auto.refused() == ""
    _ended(auto, why)
    auto.later(days=1)
    assert "tried and didn't go" in auto.refused()


@pytest.mark.parametrize("why", [apply_form.TOOK_BACK, applications.HELD_BACK, applications.ANSWERS_CHANGED, applications.AUTO_OFF, "",
                                 applications.BUSY, applications.LOST, applications.PAUSED + "3 went today.",
                                 "3 applications were sent today, and the most in a day is 3."])
def test_what_says_nothing_of_the_application_is_not_held_against_it(auto, why):
    auto.ready()
    _ended(auto, why, why)
    assert auto.refused() == ""


@pytest.mark.parametrize("why", [applications.ANSWERS_CHANGED, applications.LOST, applications.BUSY, "It has changed."])
def test_one_they_approved_themselves_and_that_did_not_go_is_theirs_to_look_at_again(auto, why):
    """As its card and the README say. A yes of Auto's own that was taken back is no such thing."""
    auto.ready()
    _ended(auto, why, by="")
    assert "approved this one yourself" in auto.refused()


@pytest.mark.parametrize("why", [form_runner.WHY["browser"], f"{apply_form.NO_ANSWER}, so nothing was sent."])
def test_a_form_filler_that_is_down_is_given_an_hour(auto, why):
    auto.ready()
    _ended(auto, why, hours=0.5)
    assert "form filler isn't working" in auto.refused()
    auto.later(minutes=31)
    assert auto.refused() == ""


def test_after_a_code_nobody_entered_it_goes_on_tomorrow(auto):
    first, second = auto.ready(1, codes=1), auto.ready(2)
    assert auto.go(1, code=lambda app: "")["state"] == BY_HAND
    assert first.sent == 1 and "code today" in auto.refused(2)
    auto.later(days=1)
    assert auto.refused(2) == "" and auto.go(2)["state"] == APPLIED and second.sent == 1


def test_the_code_is_the_persons_to_enter_and_this_one_does_not_count_against_itself(auto):
    """The last look is not asked again before the code is handed over: this one is then one
    of today's, and the limit would stop it."""
    form = auto.ready(1, codes=1)
    auto.on(per_day=1, per_week=1)
    assert auto.go(code=lambda app: "ABCD1234")["state"] == APPLIED and form.given[0][0] == "ABCD1234"


def test_one_tried_again_after_a_code_is_never_sent_by_itself(auto):
    auto.ready(1, codes=1)
    auto.go(code=lambda app: "")
    app = apply_form.read_form(auto.co, auto.d.row(1), again=True)
    assert app["auto"] == "" and app["tries"]
    app = apply_form.for_auto(auto.co, auto.d.row(1), app, applications.auto()["since"])
    assert app["auto"] == ""


@pytest.mark.parametrize("ends,halts", [((READY, READY, READY), True), ((READY, UNCONFIRMED), False), ((READY, READY, APPLIED), False),
                                        ((APPLIED, READY, UNCONFIRMED, READY), True)])
def test_three_in_a_row_that_did_not_go_end_the_day(auto, ends, halts):
    auto.ready()
    auto.on(per_day=9)
    for n, state in enumerate(ends, 50):
        app = {**applications.new(f"greenhouse-{n}"), "company": f"Old {n}", "role": "Analyst", "by": "auto"}
        applications.save(app, APPROVED)
        applications.save(app, state, "" if state == APPLIED else "It has changed.")
        auto.later(minutes=1)
    assert ("didn't go as they should" in auto.refused()) is halts
    assert auto_apply.halted(applications.auto(), full=False) == auto_apply.halted(applications.auto())
    auto.later(days=1)
    assert auto.refused() == ""


def test_a_busy_board_is_nothing_that_went_wrong(auto):
    auto.ready()
    _ended(auto, *[applications.BUSY] * 3, hours=0)
    assert auto_apply.halted(applications.auto()) == ""


# ── when ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ready,hold,goes", [
    ("2026-12-01T12:00", 0, "2026-12-01T12:00"), ("2026-12-01T12:00", 90, "2026-12-01T13:30"),
    ("2026-12-01T06:00", 0, "2026-12-01T09:00"), ("2026-12-01T06:00", 240, "2026-12-01T10:00"),
    ("2026-12-01T20:59", 0, "2026-12-01T20:59"), ("2026-12-01T21:00", 0, "2026-12-02T09:00"),
    ("2026-12-01T20:30", 60, "2026-12-02T09:00"), ("2026-12-31T23:00", 0, "2027-01-01T09:00")])
def test_it_goes_when_its_time_is_over_and_within_the_hours(auto, monkeypatch, ready, hold, goes):
    monkeypatch.setenv(notices.WEBHOOK_ENV, "")
    at = datetime.fromisoformat(ready).astimezone()
    app = {"id": "greenhouse-1", "history": [{"at": at.isoformat(timespec="seconds"), "state": READY}, {"at": "later", "state": APPROVED}]}
    settings = {**applications.auto(), "hold_minutes": hold}
    assert auto_apply.goes_at(app, settings, at) == datetime.fromisoformat(goes).astimezone()
    assert auto_apply.goes_at(app, {**settings, "hours": [0, 24], "hold_minutes": 0}, at) == at


def test_the_time_to_look_starts_when_discord_has_the_message(auto):
    auto.on(hold_minutes=120)
    form = auto.ready()
    auto.taken = False
    assert auto.tick() == (None, auto_apply.NOT_TAKEN) and len(auto.told) == 1
    row = auto.d.row(1)
    assert auto_apply.outlook(auto.co, auto.d.app(1), row) == {"goes": "", "why": auto_apply.NOT_TAKEN, "later": True}
    auto.later(minutes=59)
    assert auto.tick() == (None, auto_apply.NOT_TAKEN) and len(auto.told) == 1     # not asked again within the hour
    auto.later(minutes=1)
    auto.taken = True
    assert auto.tick() == (None, "")
    text = f"An application goes by itself at about 15:00. Open it to look it over, or to keep it back.\n{_link(auto.d.app(1))}"
    assert auto.told[1:] == [text]
    assert auto_apply.outlook(auto.co, auto.d.app(1), row)["goes"] == (NOON + timedelta(hours=3)).isoformat(timespec="seconds")
    auto.later(minutes=119)
    assert auto.tick() == (None, "") and len(auto.told) == 2 and form.sent == 0
    auto.later(minutes=1)
    assert auto.tick()[0] == "greenhouse-1" and form.sent == 1
    assert auto.told[2:] == [f"{notices.WENT}\n{_link(auto.d.app(1))}"]


def test_no_more_are_announced_than_may_go_best_first(auto):
    auto.on(hold_minutes=60, per_day=2)
    for n in (1, 2, 3):
        auto.d.role(n)
    auto.d.run()
    auto.edit("| 3 | 2026-12-01 | Co 3 | Data Engineer | 4.4/5", "| 3 | 2026-12-01 | Co 3 | Data Engineer | 4.9/5")
    auto.tick()
    auto.tick()
    assert [t.split("\n")[1] for t in auto.told] == [_link(auto.d.app(n)) for n in (3, 1)]
    auto.later(minutes=60)
    assert auto.tick()[0] == "greenhouse-3"      # one gone, one told: still no room for the third
    assert auto.tick()[0] == "greenhouse-1"
    assert [t for t in auto.told if _link(auto.d.app(2)) in t] == []


@pytest.mark.parametrize("hold", [120, 1440])
def test_a_long_time_to_look_costs_no_day(auto, hold):
    """Those told of today take tomorrow's places, not today's."""
    auto.on(per_day=2, per_week=50, hold_minutes=hold)
    auto.clock[0], days = NOON.replace(hour=6), []
    for day in range(5):
        for n in range(3):
            auto.d.role(day * 3 + n + 1, None)
        auto.d.run()
        before = auto.d.sent()
        for _ in range(12):
            auto.tick()
            auto.later(hours=2)
        days.append(auto.d.sent() - before)
    assert days[1:] == [2] * 4


def test_nobody_is_told_that_one_goes_while_auto_waits(auto):
    auto.on(hold_minutes=60, per_day=20)
    auto.ready()
    for n in (50, 51, 52):
        app = {**applications.new(f"greenhouse-{n}"), "company": f"Old {n}", "role": "Analyst", "by": applications.BY_AUTO}
        applications.save(app, APPROVED)
        applications.save(app, READY, "It has changed.")
    assert "didn't go as they should" in auto_apply.halted(applications.auto())
    auto.tick()
    assert auto.told == []
    auto.later(days=1)
    auto.tick()
    assert len(auto.told) == 1


def test_no_more_are_told_of_than_the_week_has_room_for(auto):
    auto.on(hold_minutes=60, per_day=20, per_week=3)
    for n in (1, 2):
        auto.ready(n)
    _sent_already(1, 2)(auto)
    auto.tick()
    assert len(auto.told) == 1


def test_discord_is_told_of_a_few_at_a_time(auto):
    """It turns away more than about five at once, and nothing more is said for an hour then."""
    auto.on(hold_minutes=60, per_day=20, per_week=50)
    for n in range(1, 8):
        auto.ready(n)
    auto.tick()
    assert len(auto.told) == 4
    auto.later(minutes=1)
    auto.tick()
    assert len(auto.told) == 7


@pytest.mark.parametrize("hold,hours", [(1440, [9, 21]), (120, [9, 11])])
def test_nor_does_it_with_every_place_taken(auto, hold, hours):
    """Those that wait for the person leave a day's worth of places, and with a wait past
    the next daily run each one takes its place on two of them."""
    auto.d.desk.settings.write_text(ON + "  per_day: 2\n", encoding="utf-8")
    auto.on(per_day=2, per_week=50, hold_minutes=hold, hours=hours)
    auto.clock[0], days = NOON.replace(hour=8), []
    for n in (91, 92):
        auto.d.role(n, None, NAME, RESUME, WORK)
    for day in range(5):
        for n in range(3):
            auto.d.role(day * 3 + n + 1, None)
        auto.d.run()
        before = auto.d.sent()
        for _ in range(24):
            auto.tick()
            auto.later(hours=1)
        days.append(auto.d.sent() - before)
    assert len([a for a in applications.everything() if a["state"] == OPEN and not a["parked"]]) == 2 and days[1:] == [2] * 4


def test_nobody_is_woken_by_it(auto):
    auto.on(hold_minutes=60)
    auto.ready()
    auto.later(hours=14)                         # two at night
    assert auto.tick() == (None, "") and auto.told == []
    auto.later(hours=7)
    auto.tick()
    assert "goes by itself at about 10:00" in auto.told[0]


def test_one_that_is_filled_in_again_has_its_time_again(auto):
    auto.on(hold_minutes=60)
    auto.ready()
    auto.tick()
    auto.later(minutes=60)
    auto.own.write_bytes(b"%PDF another")
    assert auto.tick()[0] is None
    auto.d.run()
    assert auto.refused().startswith(applications.PAUSED) and auto.d.built == []
    auto.tick()
    assert "at about 14:00" in auto.told[1]
    auto.later(minutes=60)
    assert auto.tick()[0] == "greenhouse-1"


def test_one_with_an_answer_that_changed_is_filled_in_again_and_goes(auto):
    form = auto.ready()
    STOPS["a name that changed"][0](auto)
    assert auto.tick() == (None, "")
    auto.d.run()
    assert form.modes() == ["read", "prepare", "prepare"] and auto.tick()[0] == "greenhouse-1" and form.sent == 1


def test_the_message_that_it_goes_leaves_the_others_to_be_said(auto):
    """That it needs them after all, and once only how an earlier yes ended."""
    auto.on(hold_minutes=60)
    form = auto.ready()
    auto.tick()
    auto.on(min_score=5)
    assert notices.about(auto.d.app(1), 0) == (notices.WAITING, notices.FILLED_IN)
    auto.on()
    form.form["seen"] = "v2"                     # the employer has changed the form
    auto.later(minutes=60)
    auto.tick()
    app = auto.d.app(1)
    assert app["state"] == OPEN and auto.told[-1] == f"{notices.NOT_SENT}\n{_link(app)}"
    auto.later(days=1)
    auto.d.run()
    auto.on(hold_minutes=60)
    auto.tick()
    assert "goes by itself" in auto.told[-1] and notices.about(auto.d.app(1), 0) == ("", "")


# ── which one ────────────────────────────────────────────────────────────────

def test_the_best_score_goes_first_and_then_the_one_ready_longest(auto):
    for n in (3, 2, 1):
        auto.ready(n)
        auto.later(minutes=1)
    auto.edit("| 2 | 2026-12-01 | Co 2 | Data Engineer | 4.4/5", "| 2 | 2026-12-01 | Co 2 | Data Engineer | 4.9/5")
    first = auto_apply.next_one(auto.co, applications.auto())[0]["id"]
    assert first == "greenhouse-2"
    assert auto_apply.next_one(auto.co, applications.auto(), skip={first})[0]["id"] == "greenhouse-3"
    assert [auto.tick()[0] for _ in range(4)] == ["greenhouse-2", "greenhouse-3", "greenhouse-1", None]


def test_one_bad_record_keeps_no_other_back_and_is_reported(auto, monkeypatch, capsys):
    for n in (1, 2):
        auto.ready(n)
    look = apply_form.look_again
    monkeypatch.setattr(apply_form, "look_again", lambda co, row, app: {}["Co 1"] if row["company"] == "Co 1" else look(co, row, app))
    assert auto.tick() == ("greenhouse-2", "KeyError")
    out = capsys.readouterr().out
    assert "(KeyError)" in out and "Co 1" not in out


def test_a_record_that_cannot_be_read_stops_all_of_them(auto):
    """It may be the record of one that was sent."""
    auto.ready()
    applications.folder("greenhouse-50").mkdir()
    (applications.folder("greenhouse-50") / applications.RECORD).write_text("{", encoding="utf-8")
    with pytest.raises(Refused, match="can't be read"):
        auto_apply.next_one(auto.co, applications.auto())
    with pytest.raises(Refused, match="can't be read"):
        auto_apply.say_yes(auto.co, "greenhouse-1")


def test_it_says_yes_only_to_one_that_is_waiting(auto):
    auto.ready()
    _approve(auto.d, 1)
    for app_id in ("greenhouse-1", "greenhouse-50"):
        with pytest.raises(Refused, match="isn't waiting"):
            auto_apply.say_yes(auto.co, app_id)
    assert "by" not in auto.d.app(1)


# ── the person's own hand ────────────────────────────────────────────────────

def test_switching_it_off_takes_back_its_own_yes_and_no_other(auto):
    for n in (1, 2):
        auto.ready(n)
    auto_apply.say_yes(auto.co, "greenhouse-1")
    _approve(auto.d, 2)
    applications.set_auto({"on": False})
    assert (auto.d.app(1)["state"], auto.d.app(1)["why"]) == (READY, applications.AUTO_OFF) and auto.d.app(2)["state"] == APPROVED
    assert notices.about(auto.d.app(1)) == ("", "")


def test_one_kept_back_is_filled_in_again_and_never_sent_but_by_them(auto):
    form = auto.ready()
    auto_apply.say_yes(auto.co, "greenhouse-1")
    app = applications.keep_back(auto.d.app(1))
    assert (app["state"], app["why"], app["yours"]) == (READY, apply_form.TOOK_BACK, True)
    app = apply_form.fill_in(auto.co, app)
    assert app["yours"] and auto.tick() == (None, "")
    said = auto.d.run()
    assert said == [] and auto.d.app(1)["state"] == READY         # nor are they told that it waits
    _approve(auto.d, 1)
    apply_form.send(auto.co, "greenhouse-1")
    assert form.sent == 1
    with pytest.raises(Refused, match="was sent"):
        applications.keep_back(auto.d.app(1))


def test_one_kept_back_is_kept_up_to_date_as_it_is(auto):
    """With their own résumé and no kit, and not for an answer that has changed since."""
    form = auto.ready()
    applications.keep_back(auto.d.app(1))
    profile = auto.co / "config" / "profile.yml"
    profile.write_text(profile.read_text(encoding="utf-8").replace("Pat Doe", "Sam Doe"), encoding="utf-8")
    auto.d.run()
    assert form.modes() == ["read", "prepare"]
    auto.own.write_bytes(b"%PDF another")
    assert auto.d.run() == []
    app = auto.d.app(1)
    assert form.modes() == ["read", "prepare", "prepare"] and app["state"] == READY and app["yours"] and auto.d.built == []
    assert (applications.folder(app["id"]) / app["files"]["resume"]["path"]).read_bytes() == b"%PDF another"


@pytest.mark.parametrize("theirs", [{"yours": True}, {"tries": ["2026-11-01T10:00:00+00:00"]}])
def test_one_of_theirs_that_was_cut_short_gets_its_kit(auto, theirs):
    auto.d.role(1)
    applications.save({**apply_form.read_form(auto.co, auto.d.row(1)), **theirs})
    auto.later(hours=2)
    auto.d.run()
    app = auto.d.app(1)
    assert app["kit"] and app["auto"] == "" and app["files"]["resume"]["ai"] and auto.d.built == ["Co 1"]


def test_it_is_no_news_after_two_days(auto):
    auto.ready()
    auto.go()
    assert notices.about(auto.d.app(1))[1] == notices.WENT
    auto.later(days=2)
    assert notices.about(auto.d.app(1)) == ("", "")


def test_an_outlook_says_nothing_while_it_is_off_or_there_is_nothing_filled_in(auto):
    blank = auto_apply.NOTHING
    auto.ready(1, NAME, RESUME, WHY)
    app = auto.d.app(1)
    assert app["state"] == OPEN and auto_apply.outlook(auto.co, app, auto.d.row(1)) == blank
    auto.ready(2)
    applications.keep_back(auto.d.app(2))
    assert auto_apply.outlook(auto.co, auto.d.app(2), auto.d.row(2)) == {**blank, "why": "You kept this one for yourself."}
    applications.set_auto({"on": False})
    assert auto_apply.outlook(auto.co, auto.d.app(2), auto.d.row(2)) == blank


@pytest.mark.parametrize("change,says,later", [
    (_sent_already(0, 0, 0), "3 went today, and the most in a day is 3.", True), (lambda a: _ended(a, "It has changed."), auto_apply.TRIED, True),
    (STOPS["another résumé"][0], auto_apply.CHANGED, True), (lambda a: applications.stop(), "Applications are stopped.", False),
    (STOPS["a lower score"][0], "Its score is under 4.", False)])
def test_what_still_goes_later_and_what_waits_for_them(auto, change, says, later):
    """Switching applications back on starts Auto afresh, so a stopped one waits."""
    auto.ready()
    change(auto)
    assert auto_apply.outlook(auto.co, auto.d.app(1), auto.d.row(1)) == {"goes": "", "why": says, "later": later}


@pytest.mark.parametrize("change", ["a lower score", "out of area", "stopped", "another of theirs", "tried before"])
def test_an_open_one_is_promised_nothing_that_will_not_be(auto, change):
    auto.ready()
    STOPS[change][0](auto)
    assert auto_apply.outlook(auto.co, {**auto.d.app(1), "state": OPEN}, auto.d.row(1))["later"] is False


def test_an_open_one_of_autos_goes_once_it_is_filled_in(auto):
    auto.ready()
    app = {**auto.d.app(1), "state": OPEN}
    row = auto.d.row(1)
    assert auto_apply.outlook(auto.co, app, row) == {**auto_apply.NOTHING, "later": True}
    assert auto_apply.outlook(auto.co, {**app, "yours": True}, row) == auto_apply.outlook(auto.co, {**app, "auto": "earlier"}, row) == auto_apply.NOTHING


def test_only_as_many_are_said_to_go_as_there_is_room_for(auto):
    auto.on(per_day=1)
    for n in (1, 2):
        auto.d.role(n)
    auto.d.run()
    auto.edit("| 2 | 2026-12-01 | Co 2 | Data Engineer | 4.4/5", "| 2 | 2026-12-01 | Co 2 | Data Engineer | 4.9/5")
    first, second = (auto_apply.outlook(auto.co, auto.d.app(n), auto.d.row(n)) for n in (2, 1))
    assert first["goes"] and second == {"goes": "", "why": auto_apply.OTHERS_FIRST, "later": True}
    auto.on(hold_minutes=60)                     # the other one was announced before the better one came
    applications.keep_told("greenhouse-1", f"{notices.GOES}{auto_apply._ready_at(auto.d.app(1))} {NOON.isoformat(timespec='seconds')}\n")
    assert auto_apply.outlook(auto.co, auto.d.app(1), auto.d.row(1))["goes"] and auto.tick()[0] is None
    auto.later(hours=1)
    assert auto.tick()[0] == "greenhouse-1"


# ── the panel ────────────────────────────────────────────────────────────────

def test_the_panel_says_what_is_set_used_waiting_and_sent(auto):
    auto.on(never=["Hooli"], per_day=9)
    _sent_already(0, 0, 3, 6)(auto)
    for n in (1, 2):
        auto.ready(n)
        auto.later(minutes=5)
    auto.go(1)
    auto.d.desk.settings.write_text(ON + "  per_day: 5\n", encoding="utf-8")
    page = auto_apply.page(auto.co)
    assert not {"since", "ai_since"} & set(page["settings"]) and page["settings"]["never"] == ["Hooli"]
    assert {k: page[k] for k in ("clock", "halted", "today", "week", "day_limit", "hidden_check", "listed", "going")} == {
        "clock": "12:10", "halted": "", "today": 3, "week": 5, "day_limit": 5, "hidden_check": True, "listed": ["Initech"], "going": 1}
    app = auto.d.app(1)
    assert page["sent"] == [{"company": "Co 1", "role": "Data Engineer", "ref": app["ref"], "state": APPLIED, "at": app["sent_at"], "ai": False}]
    auto.later(days=6)
    assert [one["company"] for one in auto_apply.page(auto.co)["sent"]] == ["Co 1"]
    auto.later(days=1)
    assert auto_apply.page(auto.co)["sent"] == []


def test_what_it_sent_and_nobody_confirmed_is_listed_the_newest_first(auto):
    auto.ready(1, ends={"outcome": "unconfirmed"})
    auto.ready(2)
    auto.go(1)
    auto.later(minutes=5)
    auto.go(2)
    assert [(one["company"], one["state"]) for one in auto_apply.page(auto.co)["sent"]] == [("Co 2", APPLIED), ("Co 1", UNCONFIRMED)]


def test_the_panel_opens_whatever_cannot_be_read_but_its_own_settings(auto):
    """Or nobody could switch it off."""
    auto.ready()
    applications.folder("greenhouse-50").mkdir()
    (applications.folder("greenhouse-50") / applications.RECORD).write_text("{", encoding="utf-8")
    page = auto_apply.page(auto.co)
    assert "greenhouse-50" in page["halted"] and page["settings"]["on"] and page["today"] is page["going"] is None
    auto.d.desk.settings.write_text("filter: {}\n", encoding="utf-8")
    page = auto_apply.page(auto.co)
    assert "never_apply" in page["halted"] and page["listed"] is None
    (applications.DIR / applications.AUTO).write_text("{", encoding="utf-8")
    with pytest.raises(Refused):
        auto_apply.page(auto.co)


# ── the daily run ────────────────────────────────────────────────────────────

def test_one_with_something_for_them_gets_its_kit_and_waits(auto):
    auto.ready(1, NAME, RESUME, WHY)
    auto.ready(2)
    app = auto.d.app(1)
    assert app["state"] == OPEN and app["auto"] == "" and auto.d.built == ["Co 1"]
    _answer(auto.d, 1, WHY["label"], "It moves data.")
    said = auto.d.run()
    assert auto.d.app(1)["state"] == READY and auto.d.app(1)["auto"] == ""
    assert said[0].startswith("1 application is waiting for you.\n1 application is ready to go by itself, as your limits allow.")
    assert "wasn't got ready" in auto.refused(1) and auto.refused(2) == ""


def test_a_drafted_answer_to_an_optional_question_is_left_blank(auto, monkeypatch):
    """The draft is the AI's, and nobody has read it."""
    optional = {**WHY, "required": False}
    on_form = apply_form.form_answers.on_form
    monkeypatch.setattr(apply_form.form_answers, "on_form", lambda *a, **k: [
        {**i, "status": "draft", "answer": "An AI's words."} if i["id"] == WHY["key"] else i for i in on_form(*a, **k)])
    form = auto.ready(1, NAME, RESUME, optional)
    app = auto.d.app(1)
    assert app["state"] == READY and app["auto"] and app["blank"] == [WHY["key"]] and auto.go()["state"] == APPLIED
    assert "An AI's words." not in json.dumps(form.runs)
    # A required one is theirs, and has its kit and its draft.
    auto.ready(2, NAME, RESUME, WHY)
    assert auto.d.app(2)["auto"] == "" and "Co 2" in auto.d.built


def _keep_all(a):
    for app in applications.everything():
        if app["state"] == READY and app["auto"] and not app.get("yours"):
            applications.keep_back(app)


@pytest.mark.parametrize("change", [_stop_and_resume, _again, _keep_all])
def test_what_became_theirs_takes_no_place_of_autos(auto, change):
    """Five wait for them and three were to go by themselves. Those three are now theirs too."""
    auto.on(per_week=50)
    for n in range(1, 9):
        auto.d.role(n, None, *[(), (NAME, RESUME, WHY)][n > 3])
    auto.d.run()
    assert len([app for app in applications.everything() if app["auto"]]) == 3
    change(auto)
    later = [auto.d.role(n, None) for n in range(11, 14)]
    assert "3 applications are ready to go by themselves" in auto.d.run()[0]
    for _ in range(4):
        auto.tick()
    assert [form.sent for form in later] == [1, 1, 1] and auto.d.sent() == 3


def test_one_that_goes_tomorrow_is_not_said_to_wait_for_them(auto):
    auto.ready()
    _ended(auto, "It has changed.", hours=0)
    assert auto_apply.why_not(auto.co, auto.d.app(1), auto.d.row(1), applications.auto()) == auto_apply.TRIED
    assert auto.d.run()[0].startswith("1 application is ready to go by itself, as your limits allow.")


def test_those_that_need_them_never_keep_the_others_out(auto):
    auto.d.desk.settings.write_text(ON + "  per_day: 2\n", encoding="utf-8")
    for n in range(1, 5):
        auto.d.role(n, None, NAME, RESUME, WORK)
    auto.d.run(limit=1)
    waiting = [app for app in applications.everything() if app["kit"]]
    parked = [app for app in applications.everything() if app.get("parked")]
    assert len(waiting) == 2 and len(parked) == 2 and auto.d.by_hand() == [parked[0]["company"]]
    rows = data.parse_applications(auto.d.desk.tracker)
    application_card.flag(auto.co, rows)
    assert {r["company"] for r in rows if r["application"]} == {app["company"] for app in waiting}
    assert len(auto.d.built) == 3                # the packet's, and none for the one that is neither
    auto.d.role(5)
    for app in parked:                           # better ones, but they came later
        n = app["id"].split("-")[1]
        auto.edit(f"| {n} | 2026-12-01 | Co {n} | Data Engineer | 4.4/5", f"| {n} | 2026-12-01 | Co {n} | Data Engineer | 4.9/5")
    said = auto.d.run(limit=1)
    assert auto.d.app(5)["state"] == READY and said[0].startswith("2 applications are waiting for you.\n1 application is ready to go by itself, as your limits allow.\n")
    assert len(auto.d.built) == 3
    # A place is free, and one of them takes it.
    n = int(waiting[0]["id"].split("-")[1])
    auto.d.role(n, status="SKIP")
    auto.d.run(limit=1)
    assert len([app for app in applications.everything() if app.get("parked")]) == 1


@pytest.mark.parametrize("asked", [{"min_score": 4.3, "per_employer": None}, {"per_employer": 1}])
def test_more_places_are_not_for_those_the_new_settings_leave_out(auto, asked):
    """They were read and parked under the old ones, and a kit costs."""
    packets.set_settings({"limit": 1})
    for n in range(1, 6):
        auto.d.role(n, "Acme" if n > 2 else None, NAME, RESUME, WORK, title=f"Engineer {n}")
    for _ in range(2):
        auto.d.run(limit=1)
    parked = [int(app["id"].split("-")[1]) for app in applications.everything() if app.get("parked")]
    assert len(parked) >= 3
    low = parked[-1]
    row = f"| {low} | 2026-12-01 | {auto.d.rows[low][0]} | Engineer {low} | "
    auto.edit(row + "4.4/5", row + "4.1/5")
    packets.set_settings({"limit": None, **asked})
    now = packets.settings()
    auto.d.run(limit=packets.NO_LIMIT, min_score=now["min_score"], per_employer=now["per_employer"] or packets.NO_LIMIT)
    apps = {int(app["id"].split("-")[1]): app for app in applications.everything()}
    waiting = sorted(n for n, app in apps.items() if app["kit"])
    if "min_score" in asked:
        assert waiting == [n for n in sorted(apps) if n != low] and apps[low]["parked"]
    else:
        assert sum(auto.d.rows[n][0] == "Acme" for n in waiting) == 1 and len(waiting) == 3


@pytest.mark.parametrize("asked", [{"min_score": 4.5}, {"per_employer": 1}])
def test_nor_do_they_go_by_themselves_once_they_need_nobody(auto, asked):
    packets.set_settings({"limit": 1})
    for n in (1, 2, 3):
        auto.d.role(n, "Acme", NAME, RESUME, WORK, title=f"Engineer {n}")
    auto.d.run(limit=1, per_employer=9)
    waiting = next(int(app["id"].split("-")[1]) for app in applications.everything() if app["kit"])
    packets.set_settings(asked)
    now = packets.settings()
    _answer(auto.d, waiting, WORK["label"], "Yes")
    auto.d.run(limit=1, min_score=now["min_score"], per_employer=now["per_employer"])
    assert not [app for app in applications.everything() if app.get("auto")]


def test_one_already_filled_in_does_not_go_under_the_score_of_the_ready_list(auto):
    auto.ready()
    assert auto.refused() == ""
    packets.set_settings({"min_score": 4.5})
    assert auto.refused() == "It didn't go by itself. Its score is under 4.5."
    packets.set_settings({"min_score": 4.0})
    assert auto.refused() == ""


def test_no_form_is_opened_once_time_is_up_though_it_needs_no_kit(auto, monkeypatch):
    forms = [auto.d.role(n) for n in (1, 2)]
    monkeypatch.setattr(packets, "RUN_FOR", -1)
    said = auto.d.run()
    assert not any(form.runs for form in forms) and "The next run carries on." in said[0]


def test_one_with_no_place_goes_by_itself_once_an_answer_of_theirs_settles_it(auto):
    auto.d.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    for n in (1, 2):
        auto.d.role(n, None, NAME, RESUME, WORK, place="Dallas, TX")
    auto.d.run(limit=1)
    parked = next(app for app in applications.everything() if app.get("parked"))
    usual_answers.save(auto.co, "home", {"street": "12 Elm Street", "city": "Dallas", "state": "TX", "zip": "75201",
                                         "country": "United States", "zone": "Central"})
    usual_answers.save(auto.co, "work", {"status": "any"})
    auto.d.run(limit=1)
    app = applications.load(parked["id"])
    assert app["state"] == READY and app["auto"] and not app["parked"] and auto.refused(app["id"].split("-")[1]) == ""


def test_the_forms_opened_in_a_day_have_an_end(auto):
    auto.d.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    for n in range(1, 8):
        auto.d.role(n, None, NAME, RESUME, WORK)
    auto.d.run()
    assert sum(len(form.runs) for form in auto.d.forms.values()) == 4


@pytest.mark.parametrize("config,sent", [("", 7), ("  per_day: 6\n", 6)])
def test_as_many_go_in_a_day_as_they_ask_for_on_the_board(auto, config, sent):
    """Past the standard five, got ready by one daily run, while no more than five wait for them."""
    auto.d.desk.settings.write_text(ON + config, encoding="utf-8")
    auto.on(per_day=7, per_week=50)
    for n in range(1, 8):
        auto.d.role(n, None, NAME, RESUME, WORK)
    for n in range(11, 21):
        auto.d.role(n)
    auto.d.run(limit=1)
    waiting = [app for app in applications.everything() if app["state"] == OPEN and not app["parked"]]
    assert len(waiting) == (6 if config else 5)
    for _ in range(12):
        auto.tick()
        auto.later(minutes=1)
    assert auto.d.sent() == sent and f"the most in a day is {sent}" in auto_apply.halted(applications.auto())
    page = auto_apply.page(auto.co)
    assert (page["today"], page["day_limit"]) == (sent, sent)
    assert packets.Day(forms=5, auto={"per_week": 100}, daily=25, read=20).room      # one run can look for more than 20


def test_no_more_are_opened_once_enough_go(auto):
    auto.d.desk.settings.write_text(ON + "  per_day: 2\n", encoding="utf-8")
    auto.on(per_day=1)
    for n in range(1, 8):
        auto.d.role(n)
    said = auto.d.run()
    assert len(applications.names()) == 3 and said[0].startswith("3 applications are ready to go by themselves, as your limits allow.\n")
    assert auto.d.run()[0].startswith("3 applications are ready to go") and len(applications.names()) == 3


def test_nothing_is_promised_once_applications_were_stopped(auto):
    auto.ready()
    applications.stop()
    assert not any("by itself" in said for said in auto.d.run())


@pytest.mark.parametrize("questions,own,alone", [
    ((NAME,), True, False), ((NAME, q("question_5", "Attach your document", "file", required=False)), True, False),
    ((NAME, {**RESUME, "required": False}), True, True), ((NAME, {**RESUME, "required": False}), False, False)])
def test_none_goes_without_their_resume_in_it(auto, questions, own, alone):
    if not own:
        auto.patch.setattr(apply_form.apply_kit, "own_resume", lambda *a, **k: None)
        auto.patch.setattr(apply_form.apply_kit, "kit_file", lambda *a, **k: None)
    auto.d.role(1, None, *questions)
    auto.d.run()
    assert bool(auto.d.app(1)["auto"]) is alone


def test_no_ai_does_not_stop_them(auto, monkeypatch):
    from pipeline.app import features
    monkeypatch.setattr(features, "kit_gaps", lambda co, hosted: [features.Gap("provider", "admin", "No AI key.")])
    auto.ready(1)
    auto.ready(2, NAME, RESUME, WHY)
    assert auto.d.app(1)["state"] == READY and auto.refused(1) == "" and auto.d.built == []
    assert auto.d.app(2)["parked"] and auto.d.by_hand() == []


def test_a_form_that_would_not_fill_in_leaves_a_packet_and_is_tried_again(auto):
    form = auto.ready(1, prepare={"outcome": "not_sent", "why": "slow"})
    assert auto.d.app(1)["state"] == OPEN and auto.d.by_hand() == ["Co 1"]
    form.on_prepare = None
    auto.d.run()                                 # it sits this one out
    auto.d.run()
    assert auto.d.app(1)["state"] == READY and auto.refused() == ""


def test_one_that_asks_more_once_it_is_filled_in_is_theirs(auto):
    auto.ready(1, more=[WHY])
    app = auto.d.app(1)
    assert app["state"] == OPEN and app["auto"] == "" and app["kit"] and auto.d.built == ["Co 1"]


COVER = q("cover_letter", "Cover Letter", "file")


@pytest.mark.parametrize("questions,form", [
    ((NAME, RESUME, COVER), {}), ((NAME, RESUME), {"title": "Night Baker"}), ((NAME, RESUME), {"company": "Vandelay"}),
    ((NAME, RESUME), {"words": ["Apply", JD_AGREE]}), ((NAME,), {"read": {"outcome": "not_sent", "why": "login"}})])
def test_nothing_that_needs_them_is_stamped(auto, questions, form):
    """A letter, another title or employer on the form, a line to agree to, a login."""
    auto.d.role(1, None, *questions)
    auto.d.forms["greenhouse-1"] = type(auto.d.forms["greenhouse-1"])(*questions, **{"company": "Co 1", **form})
    auto.d.run()
    assert not auto.d.app(1).get("auto") and auto.d.app(1)["state"] in (OPEN, BY_HAND) and auto.d.built == ["Co 1"]


def test_what_a_yes_covers_is_looked_at_before_the_yes(auto):
    auto.ready()
    app = auto.d.app(1)
    applications.save({**app, "agreed": ["A line this form had no more."]})
    assert auto_apply.CHANGED in auto.refused()


def _another_check(a):
    path = a.d.desk.settings
    path.write_text(path.read_text(encoding="utf-8").replace("hidden_check: stop", "hidden_check: send"), encoding="utf-8")


def test_one_they_started_stays_theirs_when_the_daily_run_opens_it_again(auto):
    """Its card said that it goes only when they approve it, and a rule had barred it then."""
    path = auto.d.desk.settings
    path.write_text(path.read_text(encoding="utf-8").replace("hidden_check: send", "hidden_check: stop"), encoding="utf-8")
    form = auto.d.role(1, None)
    apply_form.start(auto.co, auto.d.row(1), theirs=True)
    assert auto.d.app(1)["state"] == BY_HAND
    _another_check(auto)
    auto.later(days=1, hours=1)
    auto.d.run()
    app = auto.d.app(1)
    assert app["state"] == READY and app["theirs"] and not app["auto"]
    auto.tick()
    assert form.sent == 0


def test_a_letter_to_one_employer_goes_to_no_other(auto):
    """Whatever was saved before a word was known for it counts too."""
    letter = q("question_7", "Message to the hiring team", required=False)
    auto.d.role(1, None, NAME, RESUME, {**letter, "required": True})
    auto.d.run()
    _answer(auto.d, 1, letter["label"], "Your rail network is why I am writing.")
    saved = form_answers._approved_path()
    saved.write_text(saved.read_text(encoding="utf-8").replace(f'"only": "{json.loads(saved.read_text(encoding="utf-8"))["answers"][0]["only"]}"',
                                                               '"only": ""'), encoding="utf-8")
    form = auto.d.role(2, None, NAME, RESUME, letter)
    auto.d.run()
    auto.tick()
    assert form.sent == 1 and "question_7" not in auto.d.app(2)["answers"]


PROJECT = q("question_7", "Describe a project you are proud of.", required=False)
TEXT = "The signalling rewrite, since your own lines have the same problem and I would like to help with that."


@pytest.mark.parametrize("employer", ["Globex", "Globex, Inc.", "Globex Corporation", "The Globex Company"])
def test_an_answer_that_names_its_employer_goes_to_no_other(auto, employer):
    """However short, and however the board writes the name."""
    auto.d.role(1, employer, NAME, RESUME, {**PROJECT, "required": True})
    auto.d.run()
    _answer(auto.d, 1, PROJECT["label"], "What I'd do at Globex.")
    form = auto.d.role(2, None, NAME, RESUME, PROJECT)
    auto.d.run()
    auto.tick()
    assert form.sent == 1 and "question_7" not in auto.d.app(2)["answers"]


@pytest.mark.parametrize("answer,goes", [(TEXT, False), ("A step counter", True)])
def test_a_text_written_on_another_employers_form_is_not_sent_unseen(auto, answer, goes):
    """No list of words knows every question that asks for one. A short fact is used again."""
    auto.d.role(1, None, NAME, RESUME, {**PROJECT, "required": True})
    auto.d.run()
    _answer(auto.d, 1, PROJECT["label"], answer)
    form = auto.d.role(2, None, NAME, RESUME, PROJECT)
    asks = auto.d.role(3, None, NAME, RESUME, {**PROJECT, "required": True})
    auto.d.run()
    auto.tick()
    auto.tick()
    assert form.sent == 1 and auto.d.app(2)["answers"].get("question_7") == ({"text": answer} if goes else None)
    # Where it is required it is filled in, and the person looks at it first.
    app = auto.d.app(3)
    assert asks.sent == goes and app["state"] == (APPLIED if goes else READY) and app["answers"]["question_7"] == {"text": answer}


def test_but_on_the_form_it_was_written_on_it_is(auto):
    """One left for later, answered on its own card before it got a kit."""
    auto.d.desk.settings.write_text(ON + "  per_day: 1\n", encoding="utf-8")
    for n in (1, 2):
        auto.d.role(n, None, NAME, RESUME, {**PROJECT, "required": True})
    auto.d.run(limit=1)
    parked = next(app for app in applications.everything() if app.get("parked"))
    n = int(parked["id"].split("-")[1])
    _answer(auto.d, n, PROJECT["label"], TEXT)
    auto.d.run(limit=1)
    auto.tick()
    app = auto.d.app(n)
    assert app["state"] == APPLIED and app["by"] == "auto" and app["answers"]["question_7"] == {"text": TEXT}


def test_a_second_opening_under_the_forms_own_names_asks_first(auto):
    """The first was sent under the board's: a second application for one title is theirs to decide on."""
    applications.save({**applications.new("greenhouse-99"), **OLD_BOARD_NAMES}, APPLIED)
    (applications.folder("greenhouse-99") / applications.SENT).write_text(
        (NOON - timedelta(days=20)).isoformat(timespec="seconds"), encoding="utf-8")
    form = auto.d.role(1, "Globex", title="Senior Data Engineer")
    auto.d.run()
    auto.tick()
    app = auto.d.app(1)
    assert form.sent == 0 and app["state"] == OPEN and "An application for this title there was sent" in app["asks"][0]["text"]


def test_one_kept_back_under_the_boards_name_keeps_the_forms_too(auto):
    auto.ready()
    applications.save({**applications.new("greenhouse-99"), "company": "Co 1 Labs", "role": "Data Engineer", "yours": True,
                       "about": {"company": "Co 1", "title": "Data Engineer"}}, OPEN)
    assert "another application for this job" in auto.refused()


def test_asking_changes_nothing_on_the_disk(auto):
    auto.ready()
    auto.ready(2, NAME, RESUME, WHY)
    before = {p: p.read_bytes() for p in applications.DIR.rglob("*") if p.is_file()}
    for n in (1, 2):
        app, row = auto.d.app(n), auto.d.row(n)
        apply_form.needs_nobody(auto.co, row, app)
        apply_form.look_again(auto.co, row, app)
        auto_apply.outlook(auto.co, app, row)
        auto_apply.why_not(auto.co, app, row, applications.auto())
        assert app == auto.d.app(n)
    auto_apply.next_one(auto.co, applications.auto())
    assert {p: p.read_bytes() for p in applications.DIR.rglob("*") if p.is_file()} == before


def test_what_was_got_ready_before_a_switch_on_waits_for_them_even_when_it_is_done_again(auto):
    auto.ready()
    old = auto.d.app(1)["auto"]
    _again(auto)
    auto.own.write_bytes(b"%PDF another")
    said = auto.d.run()
    app = auto.d.app(1)
    assert app["auto"] == old and apply_form.outdated(auto.co, auto.d.row(1), apply_form.job_for_row(auto.d.row(1)), app) is False
    assert said[0].startswith("1 application is waiting for you.") and said[1].startswith(notices.FILLED_IN)


def test_one_got_ready_for_auto_costs_no_kit_after_it_is_switched_off(auto):
    auto.ready()
    applications.set_auto({"on": False})
    said = auto.d.run()
    assert auto.d.built == [] and said[0].startswith("1 application is waiting for you.")
    auto.own.write_bytes(b"%PDF another")
    auto.d.run()
    assert auto.d.built == ["Co 1"] and auto.d.app(1)["auto"] == "" and auto.d.app(1)["state"] == READY


def test_a_limit_of_none_gets_none_ready(auto):
    auto.on(per_day=0)
    auto.ready()
    assert auto.d.app(1)["auto"] == "" and auto.d.built == ["Co 1"]


@pytest.mark.parametrize("unread", [False, True])
def test_a_markdown_resume_is_made_a_pdf_first(auto, monkeypatch, unread):
    from pipeline import apply_kit
    made = []
    monkeypatch.setattr(apply_kit, "_render_base", lambda root: made.append(root))
    if unread:
        applications.set_auto({"on": False})
    auto.ready()
    assert made == ([] if unread else [auto.d.desk.tmp])


# ── a fortnight in which nobody answers anything ─────────────────────────────

@pytest.mark.parametrize("hold,week", [(0, 14), (120, 9)])
def test_it_keeps_going_every_day_and_never_over_its_limits(auto, hold, week):
    """Two new roles that go by themselves and two that need the person, each day. The
    second kind soon fills its places and is never answered."""
    auto.on(per_day=2, per_week=week, hold_minutes=hold)
    days, n = [], 0
    auto.clock[0] = NOON.replace(hour=6)
    for _ in range(14):
        for questions in ((), (), *[(NAME, RESUME, WHY)] * 2):
            n += 1
            auto.d.role(n, None, *questions)
        auto.d.run()
        before = auto.d.sent()
        for _ in range(18):                      # every hour until midnight
            auto.tick()
            auto.later(hours=1)
        days.append(auto.d.sent() - before)
        auto.later(hours=6)
    assert max(days) == 2 and max(sum(days[i:i + 7]) for i in range(8)) == week
    assert days == [2] * 14 if week == 14 else days == [2, 2, 2, 2, 1, 0, 0] * 2
    assert all(form.sent <= 1 for form in auto.d.forms.values())
    waiting = [app for app in applications.everything() if app["state"] == OPEN and app["kit"]]
    assert len(waiting) == 5 and auto.d.code == 0
    assert sum(notices.WENT in text for text in auto.told) == sum(days)
