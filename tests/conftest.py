"""Shared fixtures for Millhand tests."""

import json
import os
import shutil
import sys
import tempfile
import textwrap
from pathlib import Path
from datetime import datetime, timedelta

import pytest

from pipeline import gemini_limits as gemini_limits_mod
from pipeline import scrape as scrape_mod
from pipeline import filter as filter_mod
from pipeline import bridge as bridge_mod


# The contract gate's switch (#192). These two modules drive the REAL career-ops
# (merge-tracker.mjs, batch-runner.sh), and they skip wherever no checkout is
# installed. That is every Tests run, and it is the right behaviour for a PR
# gate. For the contract gate (.github/workflows/career-ops-contract.yml) it is
# the wrong one: a run whose checkout or `npm install` the modules cannot find
# would skip every test and still come back green, which certifies a bump nobody
# tested. So while this variable is set (to anything but "", "0" or a spelling of
# off), ANY skip in these modules is reported as a failure that carries the skip's
# own reason. That covers the module-level `pytestmark`, a class or per-test mark,
# a `pytest.skip()` in a body or a fixture, a module-level `importorskip`, and an
# xfail. Every layer, on purpose, rather than
# the one mark that exists today: a contract test added later with a skip of its
# own would otherwise pass the gate by not running. Unset, nothing changes. The
# gate sets it by this name, and tests/test_contract_gate.py holds it to that.
REQUIRE_CONTRACT_ENV = "MILLHAND_REQUIRE_CONTRACT"
CONTRACT_MODULES = ("test_merge_tracker_contract.py", "test_batch_runner_contract.py",
                    "test_career_ops_map_contract.py", "test_employer_posting_contract.py")


def contract_required() -> bool:
    # Off spelled any of the usual ways, since `=false` meaning ON is the
    # quoted-"false"-is-truthy trap the repo reads tolerantly everywhere else.
    value = os.environ.get(REQUIRE_CONTRACT_ENV, "").strip().lower()
    return value not in ("", "0", "false", "no", "off")


def _fail_a_contract_skip(report, path) -> None:
    """Rewrite a skipped (or xfailed) `report` from a contract module as a failure,
    when the gate's switch is set. Leaves every other report alone."""
    if not (report.skipped and path.name in CONTRACT_MODULES and contract_required()):
        return
    longrepr = report.longrepr
    if hasattr(report, "wasxfail"):
        # The xfail's own traceback is the evidence, so it is kept beneath the
        # reason; the attribute goes, or the terminal still reports "xfailed".
        why = f"xfail: {report.wasxfail}\n{longrepr}"
        del report.wasxfail
    else:
        why = longrepr[2] if isinstance(longrepr, tuple) else str(longrepr)   # (path, lineno, "Skipped: …")
    report.outcome = "failed"
    report.longrepr = (f"{REQUIRE_CONTRACT_ENV} is set, so a skip in a career-ops "
                       f"contract module is a failure: {why}")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    # tryfirst keeps this wrapper the outermost one, so it sees the report after
    # the skipping plugin has turned a failure under xfail into a skip.
    report = yield
    _fail_a_contract_skip(report, item.path)
    return report


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_make_collect_report(collector):
    # A skip raised at import (`importorskip`, or `pytest.skip(...,
    # allow_module_level=True)`) skips the whole module during collection, and
    # no test report is ever made for it.
    report = yield
    _fail_a_contract_skip(report, collector.path)
    return report


def find_bash() -> str | None:
    """The bash the wrapper-script tests run run.sh and run-ui.sh under (no test
    runs setup.sh, on any host).

    On Windows that is Git Bash, the shell the README tells Windows users to run
    them in, and never WSL's launcher (System32\\bash.exe, or the WindowsApps
    alias), which runs the script in a Linux VM, so a pass there would say
    nothing about Git Bash. tests.yml's Windows leg is the one place these
    scripts run under Git Bash before a person runs them. None when there is no
    usable bash; the tests that need one skip.
    """
    hit = shutil.which("bash")
    if sys.platform != "win32":
        return hit
    if hit and not any(s in hit.lower() for s in ("\\system32\\", "\\windowsapps\\")):
        return hit
    local = os.environ.get("LocalAppData")
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.path.join(local, "Programs") if local else None):
        if base and (Path(base) / "Git" / "bin" / "bash.exe").is_file():
            return str(Path(base) / "Git" / "bin" / "bash.exe")
    return None


BASH = find_bash()
needs_bash = pytest.mark.skipif(BASH is None, reason="no usable bash here (on Windows: Git Bash)")


@pytest.fixture(autouse=True)
def _reset_gemini_pacers():
    """Drop the per-model rate limiter + token budget between tests.

    gemini_limits._pacers is process-global and deliberately has no production
    reset — one pace per model for the life of a run is the point. A test that
    builds a paced caller therefore leaves a limiter wound to REAL time behind
    it, and the next test to touch that model inherits it: test_batch_evaluate's
    pacing test alone would make a following call sleep 12 real seconds. Global
    because the leak is global — scoping this to the module that owns the
    registry is what let it reach the other one.
    """
    gemini_limits_mod._pacers.clear()
    gemini_limits_mod.take_pacer_wait()     # the per-thread wait ledger is global the same way
    yield
    gemini_limits_mod._pacers.clear()
    gemini_limits_mod.take_pacer_wait()


def fake_clock(advance=True):
    """A (state, monotonic, sleep) triple for the pacers.

    `advance=True` moves the clock forward by each sleep, which is what a real
    run does — use it when the assertion is about when calls actually land.
    `advance=False` leaves the clock still, so the sleeps recorded are the
    schedule the pacer computed rather than one the test drove into it."""
    state = {"t": 0.0, "sleeps": []}

    def sleep(s):
        state["sleeps"].append(s)
        if advance:
            state["t"] += s
    return state, (lambda: state["t"]), sleep


def real_pacers_on_fake_clock(monkeypatch) -> dict:
    """Swap in the REAL limiter and budget bound to a clock that advances on
    sleep, so a test asserts the pacing a run would get rather than a stand-in's
    bookkeeping. Returns the clock state ({"t", "sleeps"})."""
    st, mono, sleep = fake_clock()
    # Bind the real classes before patching: the replacements construct them,
    # and reading gemini_limits.RateLimiter from inside the lambda would find
    # the replacement itself.
    real_rl, real_tb = gemini_limits_mod.RateLimiter, gemini_limits_mod.TokenBudget
    monkeypatch.setattr(gemini_limits_mod, "RateLimiter",
                        lambda rpm: real_rl(rpm, monotonic=mono, sleep=sleep))
    monkeypatch.setattr(gemini_limits_mod, "TokenBudget",
                        lambda tpm: real_tb(tpm, monotonic=mono, sleep=sleep))
    return st


def evaluate_without_a_provider(monkeypatch) -> None:
    """Let `batch_evaluate._run_eval` reach its worker pool and its
    post-evaluation merge with no provider: every job "succeeds" without a
    call, so a test can drive the merge after evaluating."""
    from pipeline import batch_evaluate

    monkeypatch.setattr(batch_evaluate, "_check_provider", lambda p: None)
    monkeypatch.setattr(batch_evaluate, "eval_system_prompt", lambda co: "system")
    monkeypatch.setattr(batch_evaluate, "_build_caller", lambda p, m: None)

    def process(meta, *args, **_kw):
        state, state_lock = args[5], args[6]     # _process_one's positional order
        with state_lock:
            state["jobs"][meta["id"]]["status"] = "completed"
        return batch_evaluate._JobResult(True, meta["id"])

    monkeypatch.setattr(batch_evaluate, "_process_one", process)


# A profile.yml written before #227: what the scrub keeps, and the self-ID
# section it removes. Invented values, non-ASCII on purpose.
PROFILE_KEPT = (
    "# career-ops profile — edited by hand\n"
    "candidate:\n"
    "  full_name: Jane Roe\n"
    "  location: Montréal, QC\n"
)
PROFILE_DISCLOSURES = (
    "voluntary_disclosures:\n"
    "  gender: Female\n"
    "  race_ethnicity: Hispanic or Latino\n"
    "  veteran_status: I am a protected veteran\n"
    "  disability_status: Yes, I have a disability\n"
    "  data_processing_consent: true\n"
    "  save_answers: false\n"
    "  share_answers: false\n"
)


def write_profile_yml(co: Path, text: str | bytes = PROFILE_KEPT + PROFILE_DISCLOSURES) -> Path:
    """`co`/config/profile.yml holding exactly `text` — written as bytes (a str
    as UTF-8), so no platform newline translation gets between a test and the
    bytes it asserts on."""
    path = Path(co) / "config" / "profile.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
    return path


def write_leftover_prompt(batch: Path, name: str, text: str | bytes | None = None) -> Path:
    """`batch`/`name`, a worker prompt an interrupted --batch run left behind.
    By default it holds profile.yml pasted as batch-runner.sh pastes it:
    under its heading, every line indented four spaces."""
    if text is None:
        text = ("## Runtime personalization: config/profile.yml\n\n"
                + textwrap.indent(PROFILE_KEPT + PROFILE_DISCLOSURES, "    "))
    path = Path(batch) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
    return path


# Synthetic resume used by filter tests. Includes a Skills section so
# extract_keywords produces a non-empty result.
SYNTHETIC_RESUME = """
Jordan Avery
Software Engineer
Dallas, TX

PROFESSIONAL SUMMARY
Software Engineer with experience building full-stack applications.

SKILLS
Languages: Java, TypeScript, Python, SQL
Backend/Data: PostgreSQL, Supabase, Spring Boot, Express.js, Node.js, REST APIs
Frontend/Mobile: Angular, React Native, Expo, Flutter
Cloud/DevOps: AWS, Docker, Terraform, GitHub Actions

PROJECTS
Trailhead Finder
Built a cross-platform trail locator app using Expo Router and Supabase.

PROFESSIONAL EXPERIENCE
Initech
Software Engineer
Developed Angular frontend and Java/Spring Boot REST APIs.
Deployed and supported Dockerized services running on AWS ECS.

EDUCATION
University of Texas - Rio Grande Valley
Bachelor's, Computer Science
"""


@pytest.fixture
def cfg_file(tmp_path):
    """Write a minimal multi-pass search.yml to tmp_path and return its path."""
    search_yml = tmp_path / "search.yml"
    search_yml.write_text("""
searches:
  - name: "test pass"
    search_terms:
      - "software engineer"
    sites:
      - indeed
    location: "Dallas, TX"
    country_indeed: "USA"
    results_wanted: 2

filter:
  target_titles:
    - "software engineer"
  negative_titles:
    - "senior"
  min_score: 5
""")
    return search_yml


@pytest.fixture
def jobs_csv(tmp_path):
    """Write a 5-row test jobs.csv with real column names and return its path."""
    jobs_file = tmp_path / "jobs.csv"

    # Real column order from JobSpy output. Eighteen columns; each row must
    # have exactly eighteen values for headerless code (csv.DictReader is fine
    # either way but we want fixtures that exercise the real pipeline).
    columns = [
        "id", "site", "job_url", "job_url_direct", "title", "company", "location",
        "date_posted", "job_type", "salary_currency", "min_amount", "max_amount",
        "interval", "benefits", "description", "emails", "skills", "is_remote",
    ]
    header = ",".join(columns) + "\n"

    rows = [
        '1,indeed,https://indeed.com/job1,,software engineer,acme,Dallas TX,2026-05-12,fulltime,USD,100000,120000,yearly,,rest apis python,,,""\n',
        '2,indeed,https://indeed.com/job2,,backend engineer,globex,Remote,2026-05-12,fulltime,USD,90000,110000,yearly,,spring boot java,,,"true"\n',
        '3,indeed,https://indeed.com/job3,,senior engineer,acme,New York,2026-05-11,fulltime,USD,120000,150000,yearly,,python,,,""\n',
        '4,linkedin,https://linkedin.com/job4,,developer,initech,San Francisco,2026-05-01,fulltime,USD,80000,100000,yearly,,javascript react,,,"false"\n',
        '5,glassdoor,https://glassdoor.com/job5,,application developer,vandalay,Chicago,2026-05-12,fulltime,USD,70000,90000,yearly,,postgresql sql,,,""\n',
    ]

    jobs_file.write_text(header + "".join(rows))
    return jobs_file


@pytest.fixture
def filtered_csv(tmp_path):
    """Write a 3-row test filtered_jobs.csv and return its path."""
    filtered_file = tmp_path / "filtered_jobs.csv"

    header = "title,company,location,is_remote,min_amount,max_amount,interval,job_url,date_posted," \
             "relevance_score,matched_keywords\n"

    rows = [
        'software engineer,acme,Dallas TX,false,100000,120000,yearly,https://indeed.com/job1,2026-05-12,8,"keyword:python, title:software engineer"\n',
        'backend engineer,globex,Remote,true,90000,110000,yearly,https://indeed.com/job2,2026-05-12,7,"keyword:spring boot"\n',
        'developer,initech,San Francisco,false,80000,100000,yearly,https://linkedin.com/job4,2026-05-01,4,"keyword:javascript"\n',
    ]

    filtered_file.write_text(header + "".join(rows))
    return filtered_file


@pytest.fixture
def career_ops_dir(tmp_path):
    """Create a mock career-ops directory structure and return the root."""
    career_ops = tmp_path / "career-ops"
    data_dir = career_ops / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return career_ops


@pytest.fixture
def fake_pdf(tmp_path):
    """Write a dummy PDF file to tmp_path and return its path."""
    pdf_file = tmp_path / "resume.pdf"
    # pdfplumber is mocked in tests, so content doesn't matter
    pdf_file.write_bytes(b"%PDF-1.4\n%dummy pdf content")
    return pdf_file


@pytest.fixture
def patch_scrape_paths(monkeypatch, tmp_path):
    """Patch scrape.OUTPUT_PATH to write to tmp_path, create output dir, and return the path."""
    output_dir = tmp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / "jobs.csv"
    monkeypatch.setattr(scrape_mod, "OUTPUT_PATH", output_path)
    return output_path


@pytest.fixture
def patch_filter_paths(monkeypatch, tmp_path):
    """Patch filter.JOBS_PATH and filter.OUTPUT_PATH to tmp_path, return (jobs_path, output_path)."""
    output_dir = tmp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)

    jobs_path = output_dir / "jobs.csv"
    output_path = output_dir / "filtered_jobs.csv"

    monkeypatch.setattr(filter_mod, "JOBS_PATH", jobs_path)
    monkeypatch.setattr(filter_mod, "OUTPUT_PATH", output_path)

    return jobs_path, output_path


@pytest.fixture
def mock_pdf_extract(mocker):
    """Patch pdfplumber.open so the loader returns SYNTHETIC_RESUME.

    Use in any test that calls filter.run() with a fake_pdf — replaces the
    duplicated MagicMock setup that was repeated across many tests."""
    mock_pdf = mocker.MagicMock()
    mock_page = mocker.MagicMock()
    mock_page.extract_text.return_value = SYNTHETIC_RESUME
    mock_pdf.pages = [mock_page]
    mock_pdf.__enter__ = mocker.MagicMock(return_value=mock_pdf)
    mock_pdf.__exit__ = mocker.MagicMock(return_value=None)
    mocker.patch("pdfplumber.open", return_value=mock_pdf)
    return mock_pdf


@pytest.fixture(autouse=True)
def _clear_keyword_cache(monkeypatch, tmp_path):
    """Redirect filter's keyword cache to a tmp file so tests don't share
    cached YAKE output across runs (and don't pollute the real output dir)."""
    monkeypatch.setattr(
        filter_mod, "KEYWORDS_CACHE_PATH", tmp_path / "_keywords.json"
    )


@pytest.fixture(autouse=True)
def _isolate_remote_dropped(monkeypatch, tmp_path):
    """Redirect the remote-consistency guard's dropped-rows file to tmp. filter
    writes it on EVERY run — truncating when nothing was dropped, by design —
    and screen extends it, so without this each run() test would rewrite the
    real output/remote-dropped.csv and share it with the next test."""
    from pipeline import remote_signal
    monkeypatch.setattr(remote_signal, "DROPPED_PATH", tmp_path / "remote-dropped.csv")


@pytest.fixture(autouse=True)
def _isolate_status_overrides(monkeypatch, tmp_path):
    """Redirect the UI's pending-status override file to tmp so tests (e.g.
    kanban drag / recheck-discard paths) never write the real .ui-cache state."""
    from pipeline.app import data as app_data
    monkeypatch.setattr(
        app_data, "STATUS_OVERRIDES_FILE", tmp_path / "_status-overrides.json"
    )


@pytest.fixture(autouse=True)
def _isolate_state_sync(monkeypatch, tmp_path):
    """Redirect Push/Refresh's .ui-cache paths to tmp, for EVERY test.
    UI_CACHE is rmtree'd before each artifact download, so a Push or Refresh
    test reaching it unpatched deletes the developer's real .ui-cache/latest.
    Three client fixtures used to assign these on pipeline.app.server; when the
    core moved to pipeline.state_sync those assignments would have gone on
    succeeding while applying to nothing, and one module was never isolated at
    all. Autouse, on the module that owns the paths, cannot be forgotten."""
    from pipeline import state_sync
    monkeypatch.setattr(state_sync, "UI_CACHE", tmp_path / ".ui-cache" / "latest")
    monkeypatch.setattr(state_sync, "PUSHED_OVERRIDES_FILE",
                        tmp_path / ".ui-cache" / "pushed-overrides.json")
    # The last pulled cloud tracker Push resolves against, and the lock that
    # keeps a Push and a Refresh from running at once.
    monkeypatch.setattr(state_sync, "CLOUD_TRACKER_FILE",
                        tmp_path / ".ui-cache" / "cloud-applications.md")
    # Receipts for the statuses a Push saved into the local tracker.
    monkeypatch.setattr(state_sync, "SAVED_OVERRIDES_FILE",
                        tmp_path / ".ui-cache" / "saved-overrides.json")
    monkeypatch.setattr(state_sync, "SYNC_LOCK_FILE", tmp_path / ".ui-cache" / "sync.lock")
    # Refresh's report backfill: the export's scratch dir, wiped before every
    # download as UI_CACHE is, and removed again after every backfill; and the
    # record of the export run already applied.
    monkeypatch.setattr(state_sync, "REPORT_EXPORT_CACHE", tmp_path / ".ui-cache" / "report-export")
    monkeypatch.setattr(state_sync, "REPORT_EXPORT_FILE",
                        tmp_path / ".ui-cache" / "report-export.json")
    # This process's record of its own dispatches into the pipeline-state
    # group, which counts each as in flight for two minutes: one test's Run or
    # Push must not refuse the next test's.
    monkeypatch.setattr(state_sync, "_dispatches", {})


@pytest.fixture(autouse=True)
def _isolate_repo_career_ops(monkeypatch, tmp_path):
    """Point the #227 scrub's fixed checkout at tmp, for EVERY test.
    orchestrate.main() and the UI's two CLI-skill routes scrub `<repo>/career-ops`
    besides CAREER_OPS_PATH's checkout — rewriting its profile.yml, deleting its
    leftover --batch worker prompts — and neither the orchestrate tests nor the
    UI client fixtures (which reload server.py) redirect a repo root, so a test
    reaching one unpatched would edit the developer's real career-ops/. On the
    module that owns the path, as with state_sync above. Nothing creates this
    directory: the scrub finds nothing there unless a test puts it there."""
    from pipeline import _batch_common
    monkeypatch.setattr(_batch_common, "REPO_CAREER_OPS",
                        tmp_path / "_repo-root" / "career-ops")


@pytest.fixture
def fake_soffice(monkeypatch):
    """LibreOffice as a stand-in for the résumé renders: call it (with
    available=False for a machine without one) and it returns the list of
    DOCX paths `resume_tailor.render_pdf` was given, writing <stem>.pdf into
    the out_dir as soffice does."""
    from pipeline import resume_tailor

    def install(available=True):
        calls = []

        def render(docx, out_dir):
            calls.append(Path(docx))
            pdf = Path(out_dir) / (Path(docx).stem + ".pdf")
            pdf.write_bytes(b"%PDF-1.4 rendered")
            return pdf
        monkeypatch.setattr(resume_tailor, "find_soffice",
                            (lambda: "/usr/bin/soffice") if available else (lambda: None))
        monkeypatch.setattr(resume_tailor, "render_pdf", render)
        return calls
    return install


@pytest.fixture(autouse=True)
def _keep_resume_renders_in_tmp(monkeypatch, tmp_path_factory):
    """Every handoff run brings a Markdown résumé's upload PDF up to date
    (resume_markdown.ensure_base_pdf), against handoff.ROOT — which most
    handoff tests leave at the real repo — so a run test on a developer's own
    copy with a resumes/resume.md would start LibreOffice and write into their
    resumes/rendered/. In a test, only a PDF under pytest's temp root is
    rendered; anything else reads as a render that failed."""
    from pipeline import resume_markdown
    base = tmp_path_factory.getbasetemp().resolve()
    real = resume_markdown.render_base_pdf

    def under_tmp_only(md, pdf_out):
        if base in Path(pdf_out).resolve().parents:
            return real(md, pdf_out)
        return None, "not rendered outside the test's temp directory"
    monkeypatch.setattr(resume_markdown, "render_base_pdf", under_tmp_only)


@pytest.fixture(autouse=True)
def _isolate_applications(monkeypatch, tmp_path):
    """The record of real applications, and the switch that stops them, stay out of
    every test."""
    from pipeline import applications
    monkeypatch.setattr(applications, "DIR", tmp_path / "_applications")


@pytest.fixture(autouse=True)
def _no_employer_lookups(monkeypatch, request):
    """An apply kit's build looks the role up on the employer's own site, which
    is the network. A test of that step itself is marked `employer_lookup`."""
    if request.node.get_closest_marker("employer_lookup"):
        return
    from pipeline import apply_kit, packets
    monkeypatch.setattr(apply_kit, "_look_up_employer", lambda *a, **k: None)
    monkeypatch.setattr(packets, "_look_up", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_form_reads(monkeypatch):
    """A kit's build reads a published form over the network; a test that wants
    one sets this itself."""
    from pipeline import form_answers

    def refuse(url):
        raise AssertionError(f"a test read {url}")
    monkeypatch.setattr(form_answers, "_get_json", refuse)


@pytest.fixture(autouse=True)
def _keep_handoff_bootstrap_in_tmp(monkeypatch, tmp_path_factory):
    """bootstrap_handoff_dir rewrites the handoff folder's README and runbook and
    seeds PROFILE.md, and the wizard's Save and handoff.run call it on
    handoff.default_out_dir() — which _isolate_handoff_env leaves at the real
    repo's output/handoff, a developer's actual handoff folder on their own
    copy. In a test, only a folder under pytest's temp root is written."""
    from pipeline import handoff
    base = tmp_path_factory.getbasetemp().resolve()
    real = handoff.bootstrap_handoff_dir

    def under_tmp_only(out_dir, **kw):
        if base in Path(out_dir).resolve().parents:
            return real(out_dir, **kw)
        return Path(out_dir) / handoff.HANDOFF_README
    monkeypatch.setattr(handoff, "bootstrap_handoff_dir", under_tmp_only)


@pytest.fixture(autouse=True)
def _keep_sidecar_rewrites_in_tmp(monkeypatch, tmp_path_factory):
    """onboard.load_sidecar rewrites a wizard sidecar that still holds #227's
    retired fields, and the UI's onboard-status route reads the one under
    server.ROOT — which the UI client fixtures leave at the real repo — so a
    status test run on a developer's own checkout would rewrite their
    `.ui-cache/onboarding.json`. In a test, only a sidecar under pytest's temp
    root is rewritten."""
    from pipeline.app import onboard
    base = tmp_path_factory.getbasetemp().resolve()
    real = onboard._drop_retired_fields

    def under_tmp_only(sidecar, *args):
        if base in Path(sidecar).resolve().parents:
            real(sidecar, *args)
    monkeypatch.setattr(onboard, "_drop_retired_fields", under_tmp_only)


@pytest.fixture(autouse=True)
def _no_real_gh(monkeypatch):
    """No test runs the real gh, which would read or write the developer's
    own repo. Every gh call goes through gh._run, so that refuses as if gh
    were not installed (as it is not on CI), and the reads made on the way to
    what a test asserts on — the Setup wizard's secret names (the Save's
    cloud-overwrite guard) and variables (the status), and the runs ▶ Run now
    and Push look at before they dispatch — answer as a repo with none. A test
    that needs more patches its own, and tests/test_app_gh.py, which drives
    the real functions against a mocked subprocess, puts all four back."""
    from pipeline.app import gh

    def refuse(args, *_a, **_k):
        raise gh.GhNotFound(f"no real gh in tests (gh {' '.join(args)})")
    monkeypatch.setattr(gh, "_run", refuse)
    monkeypatch.setattr(gh, "list_secret_names", lambda: [])
    monkeypatch.setattr(gh, "list_variables", lambda: {})
    monkeypatch.setattr(gh, "recent_runs", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def _isolate_provider_env(monkeypatch):
    """Keep LLM-provider detection hermetic. Several modules (pipeline.filter,
    pipeline.app.server) call load_dotenv() at import time, leaking the
    developer's real .env — e.g. DEEPINFRA_API_KEY and BATCH_PROVIDER=deepinfra —
    into os.environ. That made no-key / detect-provider assertions pass or fail
    based on the local .env (and on test order). Force those imports first (so
    their one-time load_dotenv has already run), then clear the vars before every
    test; tests that need a provider set it explicitly via monkeypatch.setenv."""
    import pipeline.filter  # noqa: F401 — its import-time load_dotenv runs once here
    try:
        import pipeline.app.server  # noqa: F401 — same; optional UI dep
    except BaseException:
        # BaseException, not Exception: server.py raises SystemExit at import
        # when UI_LAN is set with no UI_PASSWORD, and _isolate_ui_env below
        # (which clears UI_LAN) has not run yet — a developer who once ran
        # run-ui.sh --lan would otherwise error out of every test in the suite.
        pass
    # Key vars derive from the provider table so a newly added provider can't
    # leak the developer's real key into tests (the DeepSeek addition slipped
    # past one hand-copied list — review finding).
    from pipeline.agent_cli import (AGENT_MODEL_ENV, BATCH_CLI_ENV,
                                    BROWSERS_PATH_ENV, CHROMIUM_PATH_ENV,
                                    XDG_CONFIG_HOME_ENV)
    from pipeline.batch_evaluate import ANTHROPIC_EFFORT_ENV, _PROVIDER_KEYS
    # BATCH_CLI too: the agent-CLI registry resolves it on every request, and a
    # developer's `.env` naming claude would flip every default-CLI assertion.
    # AGENT_MODEL: the model the CLI is launched with; a developer's `.env`
    # value would render into every command-shape assertion.
    # XDG_CONFIG_HOME: the registry reads it (through the process env) to
    # place OpenCode's config, and the prereq note renders that path.
    # The digest's delivery secrets, settings and run facts derive from its
    # own constants for the same reason: a webhook URL in a developer's .env
    # would otherwise make a test post to a real Discord channel.
    from pipeline import daily_digest
    for var in ("BATCH_PROVIDER", "BATCH_MODEL", "COVER_MODEL",
                "TAILOR_PROVIDER", "TAILOR_MODEL", ANTHROPIC_EFFORT_ENV,
                BATCH_CLI_ENV, AGENT_MODEL_ENV,
                XDG_CONFIG_HOME_ENV,
                # Playwright's browser resolution reads these, so a developer
                # inside `nix develop` (which sets PLAYWRIGHT_BROWSERS_PATH)
                # would otherwise have every unparameterised
                # `mcp_registration()` resolve a real chromium and pin it.
                BROWSERS_PATH_ENV, CHROMIUM_PATH_ENV,
                *_PROVIDER_KEYS.values(),
                "OLLAMA_BASE_URL",
                *daily_digest.SECRET_VARS, *daily_digest.SETTING_VARS,
                *daily_digest.RUN_VARS):
        monkeypatch.delenv(var, raising=False)
    # Set to "" rather than removed: a test that reloads server.py loads .env again.
    from pipeline import notices
    for var in (notices.WEBHOOK_ENV, notices.BOARD_URL_ENV):
        monkeypatch.setenv(var, "")


def pytest_configure(config):
    config.addinivalue_line("markers", "by_hand: keeps the rule that no agent is given a role on LinkedIn, "
                                       "Indeed or a form that checks for bots, which every other test lifts")


@pytest.fixture(autouse=True)
def _agents_may_apply_on_every_site(monkeypatch, request):
    """The hand-off's tests use LinkedIn and Indeed links for what is the same on
    every site. A test of the rule that no agent is given one there
    (handoff.by_hand) is marked `by_hand`."""
    if request.node.get_closest_marker("by_hand"):
        # A build then looks those roles up at their employers, on the network.
        from pipeline import employer_posting
        monkeypatch.setattr(employer_posting, "find", lambda *a, **k: {})
        return
    from pipeline import handoff
    monkeypatch.setattr(handoff, "BY_HAND_BOARDS", ())
    monkeypatch.setattr(handoff, "by_hand", lambda url: "")


@pytest.fixture(autouse=True)
def _isolate_handoff_env(monkeypatch):
    """Keep handoff runs hermetic. The developer's .env (leaked via load_dotenv
    at import time — see _isolate_provider_env) sets HANDOFF_JOB_LOG and
    HANDOFF_OUT_DIR to real paths: a real JOB_LOG.md would seed the tracker with
    the developer's actual applied/skipped roles (run() reads HANDOFF_JOB_LOG
    when no job_log is passed), and a real out-dir would make run() read/write
    outside tmp_path. Clear both before every test; tests that need them set them
    explicitly via monkeypatch.setenv. The submit policy is cleared the same way
    (its name comes from the module constant, so a rename can't leave a stale
    string here): a developer's .env set to submit-all would flip every README /
    prompt / fallback-row assertion that pins the stop-before-submit default.
    The claim TTL likewise: a developer's HANDOFF_CLAIM_TTL_HOURS=0 would
    silently disable every claim-expiry assertion."""
    from pipeline.handoff import CLAIM_TTL_ENV, SUBMIT_POLICY_ENV
    for var in ("HANDOFF_JOB_LOG", "HANDOFF_OUT_DIR", SUBMIT_POLICY_ENV, CLAIM_TTL_ENV):
        monkeypatch.delenv(var, raising=False)


# What _isolate_ui_env clears when pipeline.app.server has not been imported —
# the UI deps may not be installed, and importing it here would run its
# load_dotenv() over the isolation the other fixtures just did. Pinned against
# the module's own constants by tests/test_app_server.py.
LAN_ENV_FALLBACK = ("UI_LAN", "UI_PASSWORD", "UI_ALLOWED_HOSTS")
LAN_ENV_NAME_FALLBACK = "UI_LAN"
DEPLOYMENT_ENV_FALLBACK = ("UI_TRUST_LOOPBACK_PEER", "UI_REMOTE_OWNER")


@pytest.fixture(autouse=True)
def _isolate_ui_env(monkeypatch):
    """Keep the UI's LAN mode off in tests. server.py reads UI_LAN, UI_PASSWORD
    and UI_ALLOWED_HOSTS at request time (a developer's .env leaks them via
    load_dotenv the same way — see _isolate_provider_env), and under UI_LAN
    every request needs Basic auth, so a leaked UI_LAN=1 would 401 every route
    test. UI_LAN is set to "" rather than deleted: the client fixtures reload
    server.py, whose load_dotenv(override=False) re-adds a deleted name but
    leaves a present-and-empty one alone — and an empty UI_LAN is "off" to
    _lan_enabled — which also keeps that reload from hitting the import-time
    "UI_LAN without UI_PASSWORD" SystemExit on a developer's machine.

    The names come from the module constant when the module is ALREADY loaded,
    and from the literals otherwise — this fixture must never be the thing that
    IMPORTS server.py. Only one fixture may do that, and it is
    _isolate_provider_env, which imports it deliberately BEFORE clearing the
    provider keys, precisely so the module's load_dotenv(override=False) cannot
    put a developer's real keys back afterwards. Importing here too made that
    guarantee rest on two autouse fixtures' relative order — and on the fact
    that `except Exception` does not catch the import-time SystemExit a
    developer with UI_LAN=1 and no password would raise, which would then error
    every test in the suite from this fixture. The fallback cannot drift
    silently: tests/test_app_server.py::TestLanEnvExampleMirror pins it against
    the module's own constants (that file has server.py imported for real).

    The deployment names (loopback trust, the remote owner) are set to "" for
    the same reason UI_LAN is: a developer whose .env carries
    UI_TRUST_LOOPBACK_PEER=1 would otherwise have it re-added by every reload
    and see the admin's rights in every LAN test. Empty is "off" to both, and
    an empty owner is not a configured one, so no reload hits the owner-mode
    startup refusals either. Their fallback is pinned the same way, by
    tests/test_app_server.py::TestRemoteOwnerEnv."""
    srv = sys.modules.get("pipeline.app.server")
    LAN_ENV_VARS = getattr(srv, "LAN_ENV_VARS", LAN_ENV_FALLBACK)
    UI_LAN_ENV = getattr(srv, "UI_LAN_ENV", LAN_ENV_NAME_FALLBACK)
    for var in LAN_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv(UI_LAN_ENV, "")
    for var in getattr(srv, "DEPLOYMENT_ENV_VARS", DEPLOYMENT_ENV_FALLBACK):
        monkeypatch.setenv(var, "")


@pytest.fixture(autouse=True)
def _isolate_resume_env(monkeypatch):
    """Keep resume resolution hermetic. RESUME_PATH leaks from the developer's
    .env the same way (see _isolate_provider_env), and resolve_resume_path
    honours it *verbatim* — it outranks the resumes/resume.{pdf,docx,odt} probe
    and is returned even when missing. So a copy that sets it (i.e. every
    configured one) resolves a tmp_path probe to a file that isn't there, and
    tests asserting "a resume is on disk" fail on exactly the installs the
    feature exists for, while staying green wherever .env leaves it commented
    out. Clear it before every test; tests that need it set it explicitly via
    monkeypatch.setenv, as test_filter.py's do.

    Does NOT survive a fixture that reloads pipeline.app.server: its module-level
    load_dotenv(override=False) re-adds whatever this deleted. Tests taking the
    `client` fixture must still clear RESUME_PATH themselves, after the reload —
    which is why test_app_server.py's five hand-clears are load-bearing, not
    redundant with this fixture. The other modules whose client fixture reloads
    the server (test_app_skills, test_app_handoff, test_app_local_run,
    test_app_local_search, test_recheck_server) have no RESUME_PATH-dependent
    assertion today; one added there needs its own clear after the reload."""
    monkeypatch.delenv("RESUME_PATH", raising=False)


def tracker_row(source, num) -> dict:
    """Tracker row `num` as the UI's parser reads it, from a path or the text
    of an applications.md. KeyError when the row is not there."""
    from pipeline.app import data
    rows = (data.parse_applications_text(source) if isinstance(source, str)
            else data.parse_applications(source))
    return {r["num"]: r for r in rows}[str(num)]


@pytest.fixture
def alias_table(tmp_path, monkeypatch):
    """Pin the alias table header detection reads: `pin()` for no checkout at
    all (CI, `run-ui.sh --data`: the baked fallback), `pin({...})` for a
    checkout shipping that tracker-aliases.json.

    `header_aliases` reads career-ops' own table whenever CAREER_OPS_PATH
    resolves to a checkout, and ./career-ops is one locally and absent in CI —
    so a detection test that does not choose asks a different table on each,
    and a label only one of them knows passes on exactly one. The contract
    cache keys on (path, mtime), so it is cleared on the way in and out."""
    from pipeline import tracker_layout

    def reset():
        tracker_layout._contract_cache.clear()
        tracker_layout._dir_cache.clear()

    def pin(table=None):
        checkout = tmp_path / ("no-checkout" if table is None else "alias-checkout")
        if table is not None:
            checkout.mkdir(exist_ok=True)
            (checkout / "tracker-aliases.json").write_text(json.dumps(table), encoding="utf-8")
        monkeypatch.setenv("CAREER_OPS_PATH", str(checkout))
        reset()

    yield pin
    reset()


@pytest.fixture
def patch_bridge_paths(monkeypatch, tmp_path):
    """Patch bridge.FILTERED_PATH to tmp_path and return the path."""
    filtered_path = tmp_path / "filtered_jobs.csv"
    monkeypatch.setattr(bridge_mod, "FILTERED_PATH", filtered_path)
    return filtered_path


# ── A stand-in for the `claude` CLI (#299) ──────────────────────────────────
# Tests never run the real one: every call would spend the developer's plan.
# The event shapes are the ones Claude Code 2.1.354 printed in stream-json.

_CLAUDE_STUB = '''
import glob, itertools, json, os, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
CALLS = os.path.join(HERE, "calls")
ORDER = itertools.count()
with open(os.path.join(HERE, "scenario.json"), encoding="utf-8") as handle:
    scenario = json.load(handle)
argv = sys.argv[1:]

def log(record):
    # A file per record: Windows does not keep two processes' appends to one
    # file apart. Renamed into place, so a reader never sees half of one.
    name = f"{time.time_ns()}-{os.getpid()}-{next(ORDER)}-{record['kind']}"
    path = os.path.join(CALLS, name)
    with open(path + ".part", "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    os.replace(path + ".part", path + ".json")

if "auth" in argv:
    log({"kind": "auth", "argv": argv, "env": dict(os.environ)})
    print(scenario["auth"] if isinstance(scenario["auth"], str) else json.dumps(scenario["auth"]))
    sys.exit(0)

system_file = argv[argv.index("--system-prompt-file") + 1]
stdin = sys.stdin.buffer.read().decode("utf-8")
with open(system_file, encoding="utf-8") as handle:
    system = handle.read()
number = len(glob.glob("*-call.json", root_dir=CALLS))
workdir = os.path.dirname(system_file)
reply = scenario["replies"][min(number, len(scenario["replies"]) - 1)]
log({"kind": "call", "argv": argv, "stdin": stdin, "system": system, "env": dict(os.environ),
     "workdir": workdir, "cwd": os.getcwd(), "cwd_files": os.listdir("."),
     "file_mode": os.stat(system_file).st_mode & 0o777,
     "dir_mode": os.stat(workdir).st_mode & 0o777})
if reply.get("grandchild"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(os.path.join(HERE, "grandchild.pid"), "w", encoding="utf-8") as handle:
        handle.write(str(child.pid))
log({"kind": "start", "at": time.time()})
time.sleep(reply.get("sleep", 0))
log({"kind": "end", "at": time.time()})
for event in reply.get("events", []):
    print(json.dumps(event))
sys.stderr.write(reply.get("stderr", ""))
sys.exit(reply.get("exit", 0))
'''

STUB_ACCOUNT_EMAIL = "plan-owner@example.org"
_STUB_AUTH = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
              "email": STUB_ACCOUNT_EMAIL, "orgName": "Example Org"}


class ClaudeStub:
    def __init__(self, bindir: Path, scratch: Path):
        self.bindir, self.scratch = bindir, scratch
        self.replies, self.auth = [self.answer("ok")], dict(_STUB_AUTH)
        (bindir / "calls").mkdir()
        self._write()

    def _write(self):
        (self.bindir / "scenario.json").write_text(
            json.dumps({"auth": self.auth, "replies": self.replies}), encoding="utf-8")

    def set(self, *replies, auth=None):
        self.replies = list(replies) or self.replies
        if auth is not None:
            self.auth = auth
        self._write()

    @staticmethod
    def _events(result: dict, *, key_source="none", limit=None, turns=1, error=None):
        return [
            {"type": "system", "subtype": "init", "tools": [], "mcp_servers": [],
             "apiKeySource": key_source, "claude_code_version": "2.1.354"},
            *([{"type": "assistant", "error": error, "message": {"content": []}}] if error else []),
            {"type": "rate_limit_event", "rate_limit_info": {
                "status": "allowed", "resetsAt": 1798473600, "rateLimitType": "seven_day",
                "overageStatus": "rejected", "isUsingOverage": False, **(limit or {})}},
            {"type": "result", "num_turns": turns, **result},
        ]

    def answer(self, text, *, stop="end_turn", sleep=0, **events):
        result = {"subtype": "success", "is_error": False, "api_error_status": None,
                  "result": text, "stop_reason": stop}
        return {"events": self._events(result, **events), "sleep": sleep}

    def failure(self, text, *, status=None, stop="stop_sequence", **events):
        # `subtype` really does say "success" on a failed call.
        result = {"subtype": "success", "is_error": True, "api_error_status": status,
                  "result": text, "stop_reason": stop}
        return {"events": self._events(result, **events), "exit": 1}

    def records(self, kind="call") -> list:
        return [json.loads(path.read_text(encoding="utf-8"))
                for path in sorted((self.bindir / "calls").glob(f"*-{kind}.json"))]


@pytest.fixture
def claude_stub(tmp_path, monkeypatch):
    """A `claude` on PATH that answers what the test says, and a private temp
    directory for the caller's files."""
    from pipeline import cli_caller

    bindir, scratch = tmp_path / "stub-bin", tmp_path / "stub-tmp"
    bindir.mkdir()
    scratch.mkdir()
    if os.name == "nt":
        script = bindir / "claude_stub.py"
        script.write_text(_CLAUDE_STUB, encoding="utf-8")
        (bindir / "claude.cmd").write_text(
            f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        launcher = bindir / "claude"
        launcher.write_text(f"#!{sys.executable}\n{_CLAUDE_STUB}", encoding="utf-8")
        launcher.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setattr(cli_caller, "_stopping", False)
    monkeypatch.setattr(cli_caller, "_refused", {})
    assert Path(shutil.which("claude")).parent == bindir, "the real claude would be run"
    return ClaudeStub(bindir, scratch)


def nameless(payload: dict) -> dict:
    """A Push's payload without the company and role each entry is sent with
    (data._named): what is left is the bare status, or what the pushed overlay
    keeps. tests/test_app_data.py::TestTheCloudChecksWhoseRowItIs has the names."""
    out = {}
    for num, value in payload.items():
        rest = {k: v for k, v in value.items() if k not in ("company", "role")}
        out[num] = rest["status"] if set(rest) == {"status"} else rest
    return out
