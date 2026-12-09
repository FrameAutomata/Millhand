"""pipeline/role_select.py: `job_for_row` turns one tracker row into the job
the per-role work takes, with no filter; `select` keeps the bulk tailors'
spending policy and builds each job the same way. (select's ordering by area
and its Skip rule are held in tests/test_app_data.py.)"""

from pipeline import role_select
from pipeline.app import data

_TRACKER = """\
| # | Date | Company | Role | Score | Status | PDF | Report | Notes |
|---|------|---------|------|-------|--------|-----|--------|-------|
| 1 | 2026-06-01 | Apexon | Engineer | 4.2/5 | Evaluated | ❌ | [001](reports/001-apexon.md) | https://www.linkedin.com/jobs/view/1 — fit |
| 2 | 2026-06-01 | Lowball | Dev | 2.0/5 | Evaluated | ❌ | [002](reports/002.md) | https://example.com/2 — low |
| 3 | 2026-06-01 | Done | Dev | 4.8/5 | Applied | ❌ | [003](reports/003.md) | https://example.com/3 — sent |
| 4 | 2026-06-01 | Nolink | Dev | 4.9/5 | Evaluated | ❌ | [004](reports/004.md) | no link here |
| 5 | 2026-06-01 | Unscored | Dev | N/A | Evaluated | ❌ | [005](reports/005.md) | https://example.com/5 |
| 6 | 2026-06-01 | Skipped | Dev | 4.4/5 | Evaluated | ❌ | [006](reports/006.md) | https://example.com/6 — Decision: Skip |
"""


def _rows(tmp_path):
    (tmp_path / "data").mkdir(parents=True)
    (tmp_path / "data" / "applications.md").write_text(_TRACKER, encoding="utf-8")
    return {r["company"]: r for r in data.parse_applications(tmp_path / "data" / "applications.md")}


class TestJobForRow:
    def test_a_row_becomes_its_job(self, tmp_path):
        job = role_select.job_for_row(_rows(tmp_path)["Apexon"])
        assert job == role_select.ApplyJob(
            num="1", company="Apexon", role="Engineer", url="https://www.linkedin.com/jobs/view/1",
            score=4.2, report_path="reports/001-apexon.md", report_num="001", area="")

    def test_no_posting_link_is_no_job(self, tmp_path):
        assert role_select.job_for_row(_rows(tmp_path)["Nolink"]) is None

    def test_it_does_not_filter(self, tmp_path):
        """Low, Applied, unscored and Skip-decided rows are all jobs: which are
        worth spending on is the caller's policy, not the conversion's."""
        rows = _rows(tmp_path)
        for company in ("Lowball", "Done", "Unscored", "Skipped"):
            assert role_select.job_for_row(rows[company]) is not None, company
        assert role_select.job_for_row(rows["Unscored"]).score is None


class TestSelectIsUnchanged:
    def test_select_keeps_its_filters_and_order(self, tmp_path):
        rows = _rows(tmp_path)
        jobs = role_select.select(tmp_path, min_score=4.0)
        assert jobs == [role_select.job_for_row(rows["Apexon"])]

    def test_select_builds_each_job_as_job_for_row_does(self, tmp_path):
        rows = _rows(tmp_path)
        for job in role_select.select(tmp_path, min_score=0.0):
            assert job == role_select.job_for_row(rows[job.company])
