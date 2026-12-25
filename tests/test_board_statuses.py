"""The stages outside the UI read the board's statuses (#194).

A status set on the board is a pending override, and after a Push a pushed
one, until a Refresh brings the cloud tracker back; the Status cell in
applications.md changes only then. The work-order, its write-back, the selector
behind cover letters and second_look, and orchestrate's re-check read the cell
alone, so a role marked Applied on the board was handed to the browser agent
again, and an agent's outcome or a Discard was written over the person's status.

Every test here goes by the tracker the board serves (CAREER_OPS_PATH) unless it
says otherwise."""

import json
import sys

import pytest

import orchestrate
from pipeline import handoff, role_select, screen, state_sync
from pipeline.app import data

HEAD = (
    "# Applications Tracker\n\n"
    "| # | Date | Company | Role | Score | Status | PDF | Report | Notes |\n"
    "|---|------|---------|------|-------|--------|-----|--------|-------|\n"
)


def _row(num, company, status="Evaluated", *, mark=""):
    return (f"| {num} | 2026-06-01 | {company} | Engineer | 4.5/5 | {status} | ❌ | "
            f"[{num:03}](reports/{num:03}.md) | "
            f"https://www.linkedin.com/jobs/view/{num}{mark} |\n")


def _tree(folder, *rows):
    (folder / "data").mkdir(parents=True)
    (folder / "data" / "applications.md").write_text(HEAD + "".join(rows), encoding="utf-8")
    return folder


@pytest.fixture
def board(tmp_path, monkeypatch):
    """`board(*rows)`: a career-ops folder holding them, which the board serves."""
    def make(*rows):
        co = _tree(tmp_path / "career-ops", *rows)
        monkeypatch.setenv("CAREER_OPS_PATH", str(co))
        return co
    return make


def _apps(co):
    return co / "data" / "applications.md"


def _drag(co, num, status):
    """A person's status change on the board, as the server's set_status records
    it: a pending override, with the by-hand mark where one is needed."""
    rows = data.parse_applications(_apps(co))
    row = next(r for r in rows if r["num"] == str(num))
    note = data.by_hand_note_for(row["notes"], status)
    data.record_row_status(rows, row, status, note=note or None)


def _pushed():
    """Push has sent every pending change, and no Refresh has run since."""
    sent = data.load_status_overrides()
    data.save_status_overrides({})
    data.save_status_overrides({k: data.pushed_overlay_value(v) for k, v in sent.items()},
                               state_sync.PUSHED_OVERRIDES_FILE)


def _cells(co):
    return {r["company"]: r["status_canonical"] for r in data.parse_applications(_apps(co))}


def _pending():
    return {data.override_identity(v)[0]: data.override_status(v)
            for v in data.load_status_overrides().values()}


def _hand_off(co, tmp_path, **kw):
    return handoff.run(queue_path=tmp_path / "no-export.jsonl", out_dir=tmp_path / "out",
                       career_ops=co, **kw)


def _offered(tmp_path, site="linkedin"):
    path = handoff.work_order_paths(tmp_path / "out", site)[0]
    return [json.loads(line)["company"] for line in path.read_text(encoding="utf-8").splitlines()]


def _agent_wrote(tmp_path, num, company, status, site="linkedin"):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    handoff.work_order_paths(out, site)[0].write_text(json.dumps({
        "rank": 1, "company": company, "role": "Engineer",
        "url": f"https://www.linkedin.com/jobs/view/{num}", "status": status}) + "\n",
        encoding="utf-8")


def _recorded(tmp_path, company, status):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    handoff.write_tracker(out / handoff.DEFAULT_TRACKER_NAME, [handoff.TrackedRole(
        key=handoff.role_key(company, "Engineer"), company=company, role="Engineer",
        status=status)])


either_side_of_a_push = pytest.mark.parametrize("push", [False, True], ids=["pending", "pushed"])


class TestTheWorkOrder:
    @either_side_of_a_push
    def test_a_role_marked_applied_on_the_board_is_not_offered(self, board, tmp_path, push):
        co = board(_row(1, "Acme"), _row(2, "Globex"))
        _drag(co, 1, "Applied")
        if push:
            _pushed()
        assert _cells(co)["Acme"] == "Evaluated"       # the cell has not caught up
        assert _hand_off(co, tmp_path) == 0
        assert _offered(tmp_path) == ["Globex"]

    @either_side_of_a_push
    def test_a_card_moved_back_to_evaluated_is_offered(self, board, tmp_path, push):
        co = board(_row(1, "Acme", "Applied"), _row(2, "Globex"))
        _drag(co, 1, "Evaluated")
        if push:
            _pushed()
        assert _hand_off(co, tmp_path) == 0
        assert _offered(tmp_path) == ["Acme", "Globex"]

    def test_but_not_one_the_hand_off_has_recorded_as_applied(self, board, tmp_path):
        """role-status.jsonl is the hand-off's own record, and a card moved back
        does not clear it: a second application is worse than a missing row."""
        co = board(_row(1, "Acme", "Applied"), _row(2, "Globex"))
        _recorded(tmp_path, "Acme", "applied")
        _drag(co, 1, "Evaluated")
        assert _hand_off(co, tmp_path) == 0
        assert _offered(tmp_path) == ["Globex"]

    @either_side_of_a_push
    def test_an_overruled_skip_is_offered_at_once(self, board, tmp_path, capsys, push):
        co = board(_row(1, "Acme", mark=" — Decision: Skip — weak fit"), _row(2, "Globex"))
        assert _hand_off(co, tmp_path) == 0
        assert _offered(tmp_path) == ["Globex"]
        # What the build tells the person about it is no longer "after Push,
        # the next daily run and a Refresh".
        said = capsys.readouterr().out
        assert "evaluator Skip: 1 of 2" in said and "Refresh" not in said
        _drag(co, 1, "Evaluated")
        if push:
            _pushed()
        assert _hand_off(co, tmp_path) == 0
        assert _offered(tmp_path) == ["Acme", "Globex"]

    def test_a_form_the_person_has_submitted_stops_coming_back(self, board, tmp_path):
        co = board(_row(1, "Acme"), _row(2, "Globex"))
        _recorded(tmp_path, "Acme", handoff.READY_STATUS)
        assert _hand_off(co, tmp_path) == 0
        assert _offered(tmp_path) == ["Acme", "Globex"]     # to finish, then fresh
        _drag(co, 1, "Applied")
        assert _hand_off(co, tmp_path) == 0
        assert _offered(tmp_path) == ["Globex"]

    def test_the_last_open_role_marked_applied_empties_the_file(self, board, tmp_path):
        """With nothing left to offer the build used to stop before it wrote
        anything, so the file on disk went on offering the role."""
        co = board(_row(1, "Acme"))
        assert _hand_off(co, tmp_path) == 0
        assert _offered(tmp_path) == ["Acme"]
        _drag(co, 1, "Applied")
        assert _hand_off(co, tmp_path) == 0
        assert _offered(tmp_path) == []

    @pytest.mark.parametrize("rows", [
        (), (_row(1, "Acme").replace("https://www.linkedin.com/jobs/view/1", "no link"),),
    ], ids=["no role", "none with a link"])
    def test_a_tracker_with_nothing_it_could_offer_is_still_an_error(self, board, tmp_path, rows):
        assert _hand_off(board(*rows), tmp_path) == 1


class TestAnotherFolder:
    """The overrides are the board's, and a pushed one is keyed by row number
    alone, so in another career-ops folder it names somebody else's role."""

    def test_its_rows_are_read_as_they_are(self, board, tmp_path):
        co = board(_row(1, "Acme"))
        _drag(co, 1, "Applied")
        _pushed()
        kept = state_sync.PUSHED_OVERRIDES_FILE.read_text(encoding="utf-8")
        other = _tree(tmp_path / "other", _row(1, "Initech"), _row(2, "Acme", "Applied"))
        assert _hand_off(other, tmp_path) == 0
        assert _offered(tmp_path) == ["Initech"]
        assert [j.company for j in role_select.select(other)] == ["Initech"]
        assert state_sync.PUSHED_OVERRIDES_FILE.read_text(encoding="utf-8") == kept

    def test_a_folder_named_only_in_dotenv_is_the_boards(self, tmp_path, monkeypatch):
        """`python -m pipeline.handoff` does not load .env and the board does:
        the folder the hand-off falls back to is then not the board's."""
        monkeypatch.delenv("CAREER_OPS_PATH", raising=False)
        monkeypatch.setattr(state_sync, "ROOT", tmp_path)
        (tmp_path / ".env").write_text("CAREER_OPS_PATH=./mine\n", encoding="utf-8")
        default = _tree(tmp_path / "career-ops", _row(1, "Initech"))
        mine = _tree(tmp_path / "mine", _row(1, "Acme"))
        _drag(mine, 1, "Applied")
        _pushed()
        assert [q.company for q in handoff.load_queue_from_tracker(default)] == ["Initech"]
        assert handoff.load_queue_from_tracker(mine) == []


class TestAnAgentsOutcome:
    @either_side_of_a_push
    @pytest.mark.parametrize("outcome", ["applied", "skip: closed"])
    def test_it_never_replaces_a_status_the_person_set(self, board, tmp_path, push, outcome):
        co = board(_row(1, "Acme"), _row(2, "Globex"))
        _drag(co, 1, "Interview")
        if push:
            _pushed()
        _agent_wrote(tmp_path, 1, "Acme", outcome)
        assert _hand_off(co, tmp_path) == 0
        assert _cells(co)["Acme"] == "Evaluated"
        assert _pending() == ({} if push else {"Acme": "Interview"})
        assert _offered(tmp_path) == ["Globex"]

    @pytest.mark.parametrize("cell, before, outcome, shown", [
        ("Rejected", None, "applied", "Applied"),
        ("Applied", "handoff", "applied", "Applied"),
        ("Rejected", "handoff", "skip: closed", "SKIP"),
    ])
    def test_it_lands_on_a_role_the_person_reopened(self, board, tmp_path, cell, before,
                                                    outcome, shown):
        """The agent was handed the role because the board shows it Evaluated,
        so what came of it belongs on the board, a `handoff` in between or not."""
        co = board(_row(1, "Acme", cell), _row(2, "Globex"))
        _drag(co, 1, "Evaluated")
        if before:
            _recorded(tmp_path, "Acme", before)
        _agent_wrote(tmp_path, 1, "Acme", outcome)
        assert _hand_off(co, tmp_path) == 0
        assert _cells(co)["Acme"] == shown and _pending() == {"Acme": shown}

    @either_side_of_a_push
    def test_an_old_one_is_not_written_again_over_a_card_moved_back(self, board, tmp_path, push):
        """A build for one site leaves the other sites' files as they are, so
        an outcome it has already recorded is read again on every such build."""
        co = board(_row(1, "Acme"), _row(2, "Globex"))
        _agent_wrote(tmp_path, 1, "Acme", "applied", site="indeed")
        assert _hand_off(co, tmp_path, board="linkedin") == 0
        assert _cells(co)["Acme"] == "Applied"
        _drag(co, 1, "Evaluated")              # it was never really sent
        if push:
            _pushed()
        assert _hand_off(co, tmp_path, board="linkedin") == 0
        assert _pending() == ({} if push else {"Acme": "Evaluated"})

    def test_nor_once_a_refresh_has_put_the_cell_back(self, board, tmp_path):
        """The cloud never had the outcome, so a Refresh leaves the cell
        Evaluated: only the pending change says the person moved the card."""
        rows = [_row(1, "Acme"), _row(2, "Globex")]
        co = board(*rows)
        _agent_wrote(tmp_path, 1, "Acme", "applied", site="indeed")
        assert _hand_off(co, tmp_path, board="linkedin") == 0
        _apps(co).write_text(HEAD + "".join(rows), encoding="utf-8")
        _drag(co, 1, "Evaluated")
        assert _hand_off(co, tmp_path, board="linkedin") == 0
        assert _cells(co)["Acme"] == "Evaluated" and _pending() == {"Acme": "Evaluated"}

    @pytest.mark.parametrize("before", ["handoff", "drafted", "applied"])
    def test_nor_a_skip_the_ledger_never_records(self, board, tmp_path, before):
        """These outrank a skip in the ledger, so the skip that followed one is
        never recorded there and would look new on every build."""
        co = board(_row(1, "Acme"), _row(2, "Globex"))
        _recorded(tmp_path, "Acme", before)
        _agent_wrote(tmp_path, 1, "Acme", "skip: closed", site="indeed")
        assert _hand_off(co, tmp_path, board="linkedin") == 0
        assert _cells(co)["Acme"] == "SKIP"             # the first time, it lands
        _drag(co, 1, "Evaluated")
        assert _hand_off(co, tmp_path, board="linkedin") == 0
        assert _pending() == {"Acme": "Evaluated"}

    def test_one_a_stopped_build_never_wrote_still_lands(self, board, tmp_path):
        """The ledger is written before the résumés are tailored and the
        tracker after, so a build stopped in between has recorded the outcome
        without showing it."""
        co = board(_row(1, "Acme"), _row(2, "Globex"))
        _recorded(tmp_path, "Acme", "applied")
        _agent_wrote(tmp_path, 1, "Acme", "applied")
        assert _hand_off(co, tmp_path) == 0
        assert _cells(co)["Acme"] == "Applied" and _pending() == {"Acme": "Applied"}


class TestTheSelector:
    """What cover letters and second_look spend on."""

    @either_side_of_a_push
    def test_it_goes_by_the_board(self, board, push):
        co = board(_row(1, "Acme"), _row(2, "Globex", "Rejected"),
                   _row(3, "Hooli", mark=" — Decision: Skip — weak fit"), _row(4, "Initech"))
        assert [j.company for j in role_select.select(co)] == ["Acme", "Initech"]
        _drag(co, 1, "Applied")
        _drag(co, 2, "Evaluated")
        _drag(co, 3, "Evaluated")
        if push:
            _pushed()
        assert [j.company for j in role_select.select(co)] == ["Globex", "Hooli", "Initech"]


class TestTheRecheck:
    """orchestrate's --recheck-liveness, as `./run.sh --recheck-liveness` starts
    it: the UI's own Re-check button already read the board."""

    @either_side_of_a_push
    @pytest.mark.parametrize("flags", [(), ("--recheck-drain",)], ids=["sweep", "drain"])
    def test_a_closed_posting_is_not_discarded_over_applied(self, board, tmp_path, monkeypatch,
                                                            flags, push):
        co = board(_row(1, "Acme"), _row(2, "Globex"))
        _drag(co, 1, "Applied")
        if push:
            _pushed()
        monkeypatch.setattr(screen, "fetch_and_classify",
                            lambda url, timeout=8: ("expired", "HTTP 404", ""))
        monkeypatch.setattr(orchestrate.notify, "notify", lambda *a, **k: None)
        cfg = tmp_path / "search.yml"
        cfg.write_text("searches: []\n", encoding="utf-8")
        monkeypatch.setattr(sys, "argv", [
            "orchestrate.py", "--config", str(cfg), "--skip-scrape", "--skip-filter",
            "--skip-screen", "--skip-bridge", "--skip-batch-prep", "--recheck-liveness", *flags])
        assert orchestrate.main() == 0
        assert _cells(co) == {"Acme": "Evaluated", "Globex": "Discarded"}
        assert _pending() == ({"Globex": "Discarded"} if push
                              else {"Acme": "Applied", "Globex": "Discarded"})
