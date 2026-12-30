"""pipeline/artifact_jds.py: the daily's artifact carries this run's strong
roles' descriptions, and a pull keeps them in their kits (#299)."""

import json
import os
from types import SimpleNamespace

import pytest

from pipeline import _batch_common, artifact_jds, employer_posting, kit_files, run_artifact
from pipeline._batch_common import APPLICATIONS_HEADER

LINKEDIN = "https://www.linkedin.com/jobs/view/{}"
CAREERS = "https://example.com/careers"
INDEED = "https://www.indeed.com/viewjob?jk={:016x}"


class Daily:
    """A career-ops as the daily leaves it, and the artifact tree beside it."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "career-ops"
        self.into = tmp_path / "artifact"
        self.manifest = tmp_path / "manifest.json"
        (self.root / "reports").mkdir(parents=True)
        (self.root / "batch" / "jds").mkdir(parents=True)
        (self.root / "data").mkdir()
        self.into.mkdir()
        self.rows, self.jobs = [], {}

    def snapshot(self):
        run_artifact._main(["snapshot", "--root", str(self.root),
                            "--manifest", str(self.manifest), "--delta", "reports"])

    def role(self, num, *, score="4.5/5", url=None, role="Engineer", jd=None, job_url=None):
        url = url or LINKEDIN.format(1000 + num)
        report = f"reports/{num:03d}-acme-2026-01-01.md"
        (self.root / report).write_text("report", encoding="utf-8")
        (self.root / "batch" / "jds" / f"{num}.txt").write_text(
            f"DESCRIPTION {num}" if jd is None else jd, encoding="utf-8")
        self.jobs[str(num)] = {"url": job_url or url, "report": report}
        self.rows.append(f"| {num} | 2026-01-01 | Acme | {role} | {score} | Evaluated | ❌ "
                         f"| [{num}](../{report}) | {url} |\n")
        self._write()

    def _write(self):
        (self.root / "data" / "applications.md").write_text(
            APPLICATIONS_HEADER + "".join(self.rows), encoding="utf-8")
        (self.root / "batch" / "batch-api-state.json").write_text(
            json.dumps({"jobs": self.jobs}), encoding="utf-8")
        (self.root / "batch" / "batch-input.tsv").write_text("id\turl\tsource\tnotes\n" + "".join(
            f"{n}\t{job['url']}\tx\t\n" for n, job in self.jobs.items()), encoding="utf-8")

    def stage(self):
        return artifact_jds.stage(self.root, self.into, self.manifest)

    def staged(self):
        return {p.name: p.read_text(encoding="utf-8").strip()
                for p in (self.into / "jds").glob("*")}


@pytest.fixture
def daily(tmp_path):
    return Daily(tmp_path)


def _name(url, role="Engineer"):
    return f"{kit_files.kit_key(url, role)}.txt"


class TestStage:
    def test_only_this_runs_roles_at_the_line(self, daily, monkeypatch):
        monkeypatch.setattr(artifact_jds, "OPEN_ROLES", 0)
        daily.role(1)                        # yesterday's
        daily.snapshot()
        daily.role(2, score="4.0/5")
        daily.role(3, score="3.9/5")
        daily.role(4, score="N/A")
        assert daily.stage() == 1
        assert daily.staged() == {_name(LINKEDIN.format(1002)): "DESCRIPTION 2"}

    def test_openings_sharing_a_page_each_get_their_own(self, daily):
        daily.snapshot()
        daily.role(1, url=CAREERS, role="Data Analyst")
        daily.role(2, url=CAREERS, role="Data Engineer")
        daily.stage()
        assert daily.staged() == {_name(CAREERS, "Data Analyst"): "DESCRIPTION 1",
                                  _name(CAREERS, "Data Engineer"): "DESCRIPTION 2"}

    def test_a_link_the_job_did_not_read_is_skipped(self, daily):
        daily.snapshot()
        daily.role(1, job_url=LINKEDIN.format(999))
        assert daily.stage() == 0

    def test_an_empty_or_huge_description(self, daily):
        daily.snapshot()
        daily.role(1, jd="")
        daily.role(2, jd="x" * (artifact_jds.MAX_CHARS + 50))
        assert daily.stage() == 1
        assert len(next(iter(daily.staged().values()))) == artifact_jds.MAX_CHARS

    def test_no_manifest_is_no_role_of_this_run(self, daily, monkeypatch):
        monkeypatch.setattr(artifact_jds, "OPEN_ROLES", 0)
        daily.role(1)
        assert daily.stage() == 0

    def test_the_best_open_roles_go_too(self, daily, monkeypatch, capsys):
        """A board that never had their descriptions gets them, up to a limit: the
        artifact must not grow with the tracker. What the limit leaves out is said."""
        monkeypatch.setattr(artifact_jds, "OPEN_ROLES", 2)
        for n, score in enumerate(("4.1/5", "4.6/5", "3.9/5", "4.4/5"), 1):
            daily.role(n, score=score, url=LINKEDIN.format(1000 + n))
        daily.role(5, score="4.9/5", url=CAREERS)      # whose description it is can't be told
        daily.snapshot()
        assert daily.stage() == 2
        assert set(daily.staged().values()) == {"DESCRIPTION 2", "DESCRIPTION 4"}
        assert "1 more open role(s) left out" in capsys.readouterr().out

    def test_no_artifact_tree_is_not_made(self, daily):
        """A tree holding only descriptions would upload as an artifact with no
        tracker, which a Refresh refuses."""
        daily.snapshot()
        daily.role(1)
        daily.into.rmdir()
        assert daily.stage() == 0 and not daily.into.exists()

    def test_the_command_never_fails_the_day(self, daily, monkeypatch, capsys):
        monkeypatch.setattr(artifact_jds, "stage",
                            lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
        assert artifact_jds.main(["--root", str(daily.root), "--manifest",
                                  str(daily.manifest), "--into", str(daily.into)]) == 0
        assert "boom" in capsys.readouterr().out


class TestTheEmployersPosting:
    """The daily asks Indeed and the employer's site, since a hosted board can't."""

    @pytest.fixture
    def looked_up(self, monkeypatch):
        asked = []

        def find(career_ops, jobs, areas):
            asked.append([j.num for j in jobs])
            for job in jobs[:1] + jobs[2:]:        # the second was never reached
                employer_posting._save(career_ops, job, employer_posting.Posting(
                    employer_posting.CONFIRMED, url=f"https://careers.example.com/{job.num}",
                    checked="2026-12-02T10:00:00+00:00"))
        monkeypatch.setattr(employer_posting, "find", find)
        return asked

    def test_indeeds_are_looked_up_once_each_and_reach_the_kit(self, daily, looked_up, tmp_path):
        daily.role(1, url=INDEED.format(1))
        daily.snapshot()
        daily.role(2, url=INDEED.format(2))
        daily.role(3)                                                       # LinkedIn's
        daily.role(4, url=INDEED.format(4), score="4.1/5")
        daily.stage()
        assert looked_up == [["2", "4", "1"]]
        co, artifact_key = tmp_path / "board", kit_files.kit_key(INDEED.format(2), "Engineer")
        assert artifact_jds.save(daily.into, co) == 4
        job = SimpleNamespace(url=INDEED.format(2), role="Engineer")
        assert employer_posting.saved(co, job).url == "https://careers.example.com/2"
        assert (daily.into / "jds" / f"{artifact_key}.json").is_file()
        assert {p.stem for p in (daily.into / "jds").glob("*.json")} == {
            artifact_key, kit_files.kit_key(INDEED.format(1), "Engineer")}

    def test_a_failed_lookup_keeps_the_descriptions(self, daily, monkeypatch, capsys):
        def broken(*a):
            raise RuntimeError("no node")
        monkeypatch.setattr(employer_posting, "find", broken)
        daily.role(1, url=INDEED.format(1))
        daily.snapshot()
        daily.role(2)
        assert daily.stage() == 2 and "no node" in capsys.readouterr().out

    def test_a_broken_tracker_reader_keeps_this_runs(self, daily, looked_up, monkeypatch):
        monkeypatch.setattr(artifact_jds, "_open_roles", lambda root: 1 / 0)
        daily.snapshot()
        daily.role(1, url=INDEED.format(1))
        assert daily.stage() == 1 and looked_up == [["1"]]


class TestSave:
    KEY = "0123456789abcdef"

    def _artifact(self, tmp_path, name, text="THE JD"):
        jds = tmp_path / "artifact" / "jds"
        jds.mkdir(parents=True, exist_ok=True)
        (jds / name).write_text(text, encoding="utf-8")
        return tmp_path / "artifact"

    def test_kept_where_a_kit_looks(self, daily):
        url = LINKEDIN.format(1001)
        daily.snapshot()
        daily.role(1)
        daily.stage()
        local = daily.root.parent / "local"
        assert artifact_jds.save(daily.into, local) == 1
        assert kit_files.read_jd(local, url + "/?trackingId=x", "Engineer") == "DESCRIPTION 1"

    def test_never_over_one_already_there(self, tmp_path):
        co = tmp_path / "co"
        assert kit_files.add_jd(co, self.KEY, "MINE")
        assert artifact_jds.save(self._artifact(tmp_path, f"{self.KEY}.txt"), co) == 0
        assert (co / kit_files.KITS_DIR / self.KEY / "jd.txt").read_text() == "MINE\n"

    @pytest.mark.parametrize("links", [True, False])
    def test_a_write_killed_part_way_leaves_no_description(self, tmp_path, monkeypatch, links):
        """A process killed mid-write runs no cleanup, so the text must not be
        under jd.txt until it is all there: nothing would write it again. And
        with no hard links the file is still made, and still only once."""
        if not links:
            def refuse(*a):
                raise PermissionError("no hard links here")
            monkeypatch.setattr(os, "link", refuse)
        path = tmp_path / "jd.txt"

        def half(out):
            out.write(b"HALF")
            out.flush()
            assert not path.exists()
            out.write(b" AND THE REST")

        assert _batch_common.create_new(path, half)
        assert not _batch_common.create_new(path, lambda out: out.write(b"other"))
        assert path.read_bytes() == b"HALF AND THE REST"
        assert [p.name for p in tmp_path.iterdir()] == ["jd.txt"]

    @pytest.mark.parametrize("name", ["jd.txt", "0123456789ABCDEF.txt", "employer.json",
                                      "0123456789abcdef.md", "0123456789abcdef0.txt",
                                      "..txt"])
    def test_only_a_kit_key_names_a_file(self, tmp_path, name):
        co = tmp_path / "co"
        assert artifact_jds.save(self._artifact(tmp_path, name), co) == 0
        assert not co.exists()

    def test_a_link_in_the_artifact_is_not_followed(self, tmp_path):
        secret = tmp_path / "secret"
        secret.write_text("SECRET", encoding="utf-8")
        art = self._artifact(tmp_path, "other")
        try:
            (art / "jds" / f"{self.KEY}.txt").symlink_to(secret)
        except OSError:
            pytest.skip("no symlinks here")
        assert artifact_jds.save(art, tmp_path / "co") == 0

    @pytest.mark.parametrize("key", ["", "../../x", "0123456789abcdef\n", None])
    def test_add_jd_refuses_what_is_not_a_key(self, tmp_path, key):
        with pytest.raises(ValueError):
            kit_files.add_jd(tmp_path, key, "text")

    def test_a_write_failure_does_not_fail_the_pull(self, tmp_path, monkeypatch):
        def refuse(*a):
            raise PermissionError("no")
        monkeypatch.setattr(kit_files, "add_jd", refuse)
        art = self._artifact(tmp_path, f"{self.KEY}.txt")
        assert artifact_jds.save(art, tmp_path / "co") == 0
