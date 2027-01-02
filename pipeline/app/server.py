"""FastAPI server for the local triage UI.

Serves a single-page frontend on localhost and a small JSON API over the
evaluation results. Read operations (list jobs, view report), status write-back
(kanban), cloud operations via the gh CLI (refresh, trigger a run, push status),
and guided onboarding (generate profile artifacts + write GitHub secrets).

Run:
    uvicorn pipeline.app.server:app --port 8000
or use the run-ui.sh launcher (Git Bash on Windows).
"""

import base64
import binascii
import contextlib
import datetime
import functools
import ipaddress
import json
import logging
import mimetypes
import os
import re
import secrets
import socket
import string
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import NamedTuple

# The names .env must never set (see load_dotenv below), and which of them the
# real environment already carried. Taken before any pipeline import, because a
# module that loads .env at import time would otherwise put a .env value in
# os.environ first and make it look like the deployment's own.
UI_REMOTE_OWNER_ENV = "UI_REMOTE_OWNER"
_NOT_FROM_DOTENV = (UI_REMOTE_OWNER_ENV,)
_PRESENT_BEFORE_DOTENV = frozenset(n for n in _NOT_FROM_DOTENV if n in os.environ)
# Every name the deployment's own environment carried, for the same reason: on
# an owner board a key whoever runs the server set (millhand-key) stays in
# charge, and the wizard's Save must not replace it in this process
# (save_local_config's `kept`), as it never would on the next start.
_ENV_BEFORE_DOTENV = frozenset(os.environ)

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.routing import Match
from pydantic import BaseModel

from pipeline.app import data, features, gh, local_run, onboard, reset, self_update, skills
from pipeline.app import tasks
from pipeline import agent_cli
from pipeline import cli_caller
from pipeline import article_digest
from pipeline import gemini_limits
from pipeline._batch_common import (
    APPLY_MIN_SCORE,
    BATCH_API_STATE,
    SKIP_BELOW,
    IncompleteResponse,
    _report_int,
    addition_row,
    build_user_message,
    load_state,
    eval_system_prompt,
    evaluation_day,
    max_report_num,
    max_tracker_num,
    read_addition,
    read_text,
    report_header_url,
    scrub_profile_yml_files,
    tail_text,
    write_job_result,
    run_merge_tracker,
)
from pipeline.batch_evaluate import (
    _build_caller,
    _call_with_retry,
    _detect_provider,
    PROVIDER_DEFAULTS,
)
from pipeline import apply_mode, net_guard, never_apply
from pipeline.role_select import job_for_row
from pipeline.screen import (
    _MAX_DESCRIPTION_CHARS,
    _MIN_CONTENT_CHARS,
    extract_description,
    fetch_and_classify,
    linkedin_guest_jd_url,
    posting_key,
)
from pipeline.search_config import LOCAL_SEARCH_CONFIG, SHARED_SEARCH_CONFIG
from pipeline.sites import (
    SUPPORTED_SITES,
    limitation_conflict,
    resolve_sites,
    unreadable_options,
)
from pipeline.stdio import line_buffer_stdout
from pipeline.tailoring_guidance import read_guidance
# Push, Refresh and ▶ Run now run in pipeline/state_sync.py, which owns the
# scratch dir, the pushed-overrides overlay and the workflow names; their
# routes here are wrappers. Read its paths through the module, never bound
# here: a copy bound here is one a test could redirect while the core wiped
# the real .ui-cache.
from pipeline import (application_card, applications, apply_form, apply_kit, auto_apply, form_answers, handoff, hosted,
                      kit_files, notices, packets, recheck, state_sync, usual_answers)
# The account's monthly Actions minutes ▶ Run now's confirmation weighs a run
# against: the digest's own figure.
from pipeline.daily_digest import MONTHLY_MINUTES

ROOT = Path(__file__).resolve().parent.parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"

# Load .env so JOB_SEARCH_REPO, API keys, BATCH_PROVIDER, etc. are visible to
# the server. Pipeline scripts call load_dotenv themselves; the server didn't,
# which meant .env values were silently ignored unless set in the shell.
# override=False so a shell-level export always wins over .env. On an owner
# board only the AI keys and model choices load (hosted.load_board_dotenv,
# the rule `hosted check` reads by too): the hosted Setup wizard writes .env.
#
# Except for a name .env must never set. UI_REMOTE_OWNER says whose sign-in
# may change this board (see the LAN section below), so it belongs to the
# deployment that does the signing-in, never to .env: that is the person's own
# file, and the Setup wizard writes to it.
def _undo_dotenv(present_before, env=None) -> list[str]:
    """Remove each name in _NOT_FROM_DOTENV that is in `env` now and was not in
    `present_before`, i.e. that only .env can have put there; returns the names
    removed. A name the real environment already carried is kept: load_dotenv
    never overrides one, so its value cannot have come from .env."""
    env = os.environ if env is None else env
    dropped = [n for n in _NOT_FROM_DOTENV if n in env and n not in present_before]
    for name in dropped:
        del env[name]
    return dropped


if (_ignored := hosted.load_board_dotenv(ROOT)):
    print(f"[ui] Owner mode: ignored {', '.join(_ignored)} from .env — on a hosted board "
          ".env may set only AI keys and model choices.")
for _name in _undo_dotenv(_PRESENT_BEFORE_DOTENV):
    print(f"[ui] Ignored {_name} from .env: it says whose sign-in may change this "
          "board, so only the deployment's own environment may set it.")


class StatusChange(BaseModel):
    num: str
    status: str
    # The company, role, posting URL and req id the board showed for the row.
    # A tab left open across a Refresh holds numbers the Refresh has since
    # given to other rows (it renumbers every row the cloud tracker lacks), so
    # the number alone can name a stranger's row — even one with the same
    # company and role, a second req for the same title, which the URL or the
    # req id tells apart (data.row_locator). Optional so an older cached app.js
    # still works.
    company: str | None = None
    role: str | None = None
    url: str | None = None
    req: str | None = None


def _career_ops_local() -> Path:
    """The local career-ops install (CAREER_OPS_PATH, resolved like
    orchestrate.py does). This is where cv.md / config / modes / output live —
    a downloaded artifact only carries reports/ + data/, so skills that need the
    CV must read from here, not from a Refresh artifact."""
    raw = os.environ.get("CAREER_OPS_PATH") or "career-ops"
    p = Path(raw)
    return p if p.is_absolute() else (ROOT / p).resolve()


def _career_ops() -> Path:
    """The data directory for reads (jobs, reports) — always the local install.
    Refresh merges the cloud artifact INTO local (offline-first), so there's a
    single durable source of truth that survives restarts and offline periods."""
    return _career_ops_local()


def _refuse_during_local_run(detail: str | None = None) -> None:
    """409 if a local pipeline run is in progress. Add-job mints the next
    report/tracker number in THIS process while a local run's eval stage mints
    them in its subprocess — running both at once collides the numbering
    (overwritten reports, duplicate tracker rows). They must not overlap.
    `detail` words the refusal for a caller with another reason."""
    if local_run.is_running():
        raise HTTPException(
            status_code=409,
            detail=detail or "A local pipeline run is in progress. Wait for it to finish — "
                             "adding a job now would collide on report/tracker numbering.",
        )


# The UI process is an entry point too, and one the buffering rule has to
# cover explicitly: uvicorn imports this module rather than running a
# __main__ block, and unlike local_run.py's child it gets no
# PYTHONUNBUFFERED. pipeline code runs in-process here — recheck.drain on a
# background thread, batch_evaluate's retry notices from Add-Job — so
# without this `./run-ui.sh > ui.log` buffers those lines for 8KB.
line_buffer_stdout()


class _PathOnly(logging.Filter):
    """The board's own requests name a company and a role after the `?`, so the
    access log keeps the path alone."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(a.partition("?")[0] if isinstance(a, str) else a for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(_PathOnly())


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    """While the server runs, so does Auto's loop (_auto_loop). One that is being sent as
    it stops isn't waited for: the next start says what became of it
    (_settle_applications)."""
    over = threading.Event()
    loop = threading.Thread(target=_auto_loop, args=(over,), daemon=True)
    loop.start()
    try:
        yield
    finally:
        over.set()
        await run_in_threadpool(loop.join, 3)


app = FastAPI(title="Millhand UI", lifespan=_lifespan)

# ── Cross-origin guard ───────────────────────────────────────────────────────
# This server binds to localhost, but "localhost" is reachable from any web page
# the user has open: a malicious site could fire a cross-origin `fetch` at
# http://localhost:8000 and trigger secret writes, cloud runs, or skill
# subprocesses (CSRF). Browsers attach an `Origin` header to such cross-origin
# requests, so we refuse any state-changing request whose Origin is present and
# not loopback. Same-origin SPA calls send a loopback Origin (allowed); non-
# browser clients (curl, tests) send no Origin (allowed).
_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _is_loopback_origin(origin: str) -> bool:
    try:
        return urllib.parse.urlsplit(origin).hostname in _LOOPBACK_HOSTS
    except ValueError:
        return False


# ── LAN mode, and who may change what ────────────────────────────────────────
# `run-ui.sh --lan` binds uvicorn to 0.0.0.0 and sets UI_LAN, so a phone on
# the home network can reach the board. That reopens two doors the loopback
# bind kept shut, and each gets its own rule:
#  - anyone on the network can reach the port, so UI_PASSWORD is REQUIRED and
#    checked on EVERY request (HTTP Basic, any username, constant-time
#    compare). The shell wrapper refuses to start without it, and this module
#    refuses to import without it — the wrapper cannot see .env; this module
#    can, so it is the check that cannot be bypassed by exporting UI_LAN alone.
#  - a browser on the network sends a non-loopback Origin, which the guard
#    above refuses, so under UI_LAN an Origin whose host is one of THIS
#    machine's names/addresses (UI_ALLOWED_HOSTS when set, else the hostname
#    and its non-loopback IPv4s, computed ONCE at startup and printed — never a
#    lookup at request time) is accepted, and the Host header must be in that
#    set and agree with it. Without the Host half, a page at evil.example whose
#    address the user typed into the browser would satisfy the Origin check.
# Past those, a request that can change state is judged by WHO sent it — one
# predicate, `_caller_may`, behind both the guard and the page's `mode.hide`:
#  - a LAN VIEWER (the default) may change status, push it, and pull the latest
#    cloud tracker (_LAN_MUTABLE). `/api/refresh` is there because without it
#    the board is FROZEN for the only people this mode exists for, who would
#    never see the roles today's run found; it reads an artifact this repo
#    produced and rewrites the tracker from it, and spends, starts and reaches
#    nothing else.
#  - the LOCAL ADMIN, someone at THIS machine, may change anything. Opt-in
#    (UI_TRUST_LOOPBACK_PEER; run-ui.sh --lan sets it), because the rule rests
#    on a DIRECT connection: a reverse proxy on this machine makes every request
#    look loopback, which would open the admin routes to anyone with the
#    password (`_peer_is_local_admin`). A proxy should still forward the real
#    address (nginx `recommendedProxySettings`, uvicorn `--forwarded-allow-ips
#    127.0.0.1`) so the rules apply per real client.
#  - the REMOTE OWNER may also make the requests in _OWNER_MUTABLE (Add-Job,
#    an apply kit's build, interview prep, an application (filled in, looked
#    over, sent, stopped), the Setup wizard's Save, its two
#    upload probes and its local settings, ▶ Run now — a search on GitHub, on
#    their own copy's minutes — and the liveness re-check, whose every fetch
#    goes to a host the code builds) and the reads in _OWNER_READS (the
#    wizard's prefill and probes, an apply kit's state and files, interview
#    prep's, and the progress of either). Opt-in
#    (UI_REMOTE_OWNER=<GitHub login>), for a deployment that signs each person
#    in before the board: its nginx maps the login to a board, swaps in that
#    board's UI_PASSWORD and sets X-Millhand-Login over anything the client
#    sent, so the password plus the owner's login means the owner's own
#    sign-in. Automation sends no login and keeps LAN rights; a login mapped to
#    the wrong board is refused rather than handed the owner's rights. .env
#    cannot set it, and it refuses to start beside loopback trust, since behind
#    the proxy every peer is loopback and the pair would make anyone who can
#    sign in the admin.
# Everything else — reset, template update, skill runs and launches, the folder
# picker, local search, a local run, the synchronous Add-Job, the work-order
# build, the MCP registration — is refused BY DEFAULT
# rather than by enumeration, so a new route stays refused until someone adds
# it to a set on purpose (tests/test_app_server.py pins both to registered
# routes). _OWNER_MUTABLE is keyed by (method, path), since one path can carry
# two methods, and holds exact paths: an owner route is a fixed-path POST with
# its ids in the body, and polling and downloads are GETs. What the owner may
# not set through a route they may reach is refused in the route
# (_OWNER_REFUSED_FIELDS), and /api/capabilities says which, so the page hides it.
# A read is open to every caller who has the password — the board, its
# reports, the status polls, the page itself (_OPEN_READS) — except those in
# _LOCAL_ONLY_READS, which answer for a control only the person at this machine
# is shown, or carry what only the person may read: the per-role hand-off
# prompt (it names paths on this server's disk), the local search-config
# editor's seed (the person's location and target roles; it sits inside the
# Run local panel), the Setup wizard's prefill (the candidate's name, email and
# location) and its two probes, the template check (those last three run `gh`
# on the server's credentials), a CLI skill's output (a tailored résumé), an
# apply kit's state and files (the résumé, the letter and the standing answers:
# pay, work authorization), interview prep's (the person's stories, pay target
# and notes about the interview), an application's (every answer on the form)
# and the progress of any of the three. Of those, _OWNER_READS are the owner's
# too: the wizard, the kits, the prep and the applications are theirs. The search editor, the skills' output and the hand-off prompt
# stay the machine's, as their controls do.
# Hiding the control hid nothing a URL could not fetch, so they are judged by
# caller too, by route template, since one carries a path parameter. Every GET route is in exactly one of
# _OPEN_READS and _LOCAL_ONLY_READS (a test holds it), so a new read is
# classified on purpose: one that returns a person's résumé or answers belongs
# in the second.
# Basic auth over plain HTTP is for a trusted home network: stop the server
# before joining another one. Outside UI_LAN the guard is byte-for-byte the
# loopback-only one above. Every name here is read from os.environ at request
# time (so tests monkeypatch them) and isolated in tests/conftest.py.
UI_LAN_ENV = "UI_LAN"
UI_PASSWORD_ENV = "UI_PASSWORD"
UI_ALLOWED_HOSTS_ENV = "UI_ALLOWED_HOSTS"
# What a PERSON sets (in .env or the shell); .env.example documents each one.
LAN_ENV_VARS = (UI_LAN_ENV, UI_PASSWORD_ENV, UI_ALLOWED_HOSTS_ENV)
UI_TRUST_LOOPBACK_PEER_ENV = "UI_TRUST_LOOPBACK_PEER"
# What a DEPLOYMENT sets — a launcher or a service unit, not a person — so
# deliberately not in LAN_ENV_VARS, which .env.example is held to. Of the two,
# only the owner is also refused from .env (_NOT_FROM_DOTENV).
DEPLOYMENT_ENV_VARS = (UI_TRUST_LOOPBACK_PEER_ENV, UI_REMOTE_OWNER_ENV)
# Set by the signing-in proxy, over whatever the client sent.
OWNER_LOGIN_HEADER = "X-Millhand-Login"
_LAN_MUTABLE = frozenset({"/api/status", "/api/push-status", "/api/refresh"})
_OWNER_MUTABLE = frozenset({
    ("POST", "/api/jobs/add-async"),
    ("POST", "/api/onboard"),
    ("POST", "/api/onboard/parse-resume"),
    ("POST", "/api/onboard/extract-text"),
    ("POST", "/api/onboard/local-config"),
    ("POST", "/api/run"),
    ("POST", "/api/recheck-liveness"),
    ("POST", "/api/kit/build"),
    ("POST", "/api/kit/answer"),
    ("POST", "/api/skills/start"),
    ("POST", "/api/application/start"),
    ("POST", "/api/application/answer"),
    ("POST", "/api/application/agree"),
    ("POST", "/api/application/self-id"),
    ("POST", "/api/application/fill"),
    ("POST", "/api/application/send"),
    ("POST", "/api/application/code"),
    ("POST", "/api/application/withdraw"),
    ("POST", "/api/application/stop"),
    ("POST", "/api/usual-answers"),
    ("POST", "/api/auto"),
    ("POST", "/api/ready"),
})
# The apply kit's reads: its state and its files.
_KIT_READS = frozenset({
    "/api/kit/{num}",
    "/api/kit/file/{key}/{kind}",
})
# Interview prep's: the prep as it stands, rendered, and its file.
_PREP_READS = frozenset({
    "/api/skills/prep/{num}",
    "/api/skills/prep/{num}/file",
})
# An application's: every answer on the form, its pictures and files, the answers
# the person gives to every form, Auto's settings with what it has sent, and how
# much the daily run keeps ready.
_APPLICATION_READS = frozenset({
    "/api/application/{num}",
    "/api/application/file/{ref}/{kind}",
    "/api/usual-answers",
    "/api/auto",
    "/api/ready",
})
# A background task's progress (pipeline/app/tasks.py's poll route): a kit
# build's, a prep's or an application's.
_TASK_READS = frozenset({"/api/tasks/{task_id}"})
# Route templates, as the router matches them (_route_template).
_LOCAL_ONLY_READS = frozenset({
    "/api/handoff/role-prompt/{num}",
    "/api/local-search",
    "/api/onboard/status",
    "/api/onboard/load-config",
    "/api/onboard/providers",
    "/api/template/status",
    "/api/skills/output/{filename}",
    *_KIT_READS,
    *_PREP_READS,
    *_APPLICATION_READS,
    *_TASK_READS,
})
# The local-only reads the remote owner may make too: the Setup wizard's, the
# apply kit's, interview prep's and an application's.
_OWNER_READS = frozenset({
    "/api/onboard/status",
    "/api/onboard/load-config",
    "/api/onboard/providers",
    *_KIT_READS,
    *_PREP_READS,
    *_APPLICATION_READS,
    *_TASK_READS,
})
# Every other GET route: open to whoever has the password.
_OPEN_READS = frozenset({
    "/api/jobs",
    "/api/reports/{report_num}",
    "/api/health",
    "/api/run-local/status",
    "/api/recheck-liveness/status",
    # Run times and the runs' links: nothing about the person, and a LAN
    # viewer's Refresh already has the server ask GitHub.
    "/api/run/status",
    "/api/capabilities",
    "/onboard",
    "/api/jobs/add-status/{job_id}",
    "/api/handoff/build-status/{job_id}",
    # FastAPI's own API description and its two viewers: the route list, no data.
    "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc",
})
# The methods the peer rule judges only for _LOCAL_ONLY_READS: the router hands
# them only to read routes and the static files (tests/test_app_server.py holds
# every route that takes one to taking no other). Every other method is judged,
# OPTIONS and any this file has never heard of included, so an unknown one is
# refused rather than trusted; the case is compared as sent, exactly as the
# router compares it.
_SAFE_METHODS = frozenset({"GET", "HEAD"})
_AUTH_CHALLENGE = 'Basic realm="Millhand"'
_TRUTHY = ("1", "true", "yes", "on")
# The shape of a GitHub login: alphanumerics and hyphens, neither end a hyphen,
# 39 characters at most. A value that is not one is a typo in the unit, and
# starting anyway would refuse the owner every request with no hint why.
_GITHUB_LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")


def _lan_enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return (env.get(UI_LAN_ENV) or "").strip().lower() in _TRUTHY


def _is_loopback_host(host: str) -> bool:
    """`localhost`, any 127.0.0.0/8 (Debian's 127.0.1.1 included) or ::1."""
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@functools.lru_cache(maxsize=1)
def _local_host_names() -> frozenset:
    """This machine's hostname and non-loopback IPv4 addresses, lowercased.

    Two sources, because either alone can come back empty: `getaddrinfo` on the
    hostname (Debian resolves it to 127.0.1.1 only, which is dropped as
    loopback) and the UDP-connect trick — `connect` on a datagram socket sends
    nothing but makes the kernel pick the outbound interface, whose address
    `getsockname` then reports. Cached: computed once per process, at startup
    under UI_LAN, never per request."""
    names: set[str] = set()
    try:
        hostname = socket.gethostname()
        if hostname:
            names.add(hostname.lower())
            for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
                names.add(info[4][0])
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            names.add(sock.getsockname()[0])
    except OSError:
        pass
    return frozenset(n for n in names if n and not _is_loopback_host(n))


def _allowed_hosts() -> frozenset:
    """The non-loopback hosts a LAN request may name in Origin/Host:
    UI_ALLOWED_HOSTS (comma-separated) when set, else this machine's own."""
    raw = os.environ.get(UI_ALLOWED_HOSTS_ENV) or ""
    listed = frozenset(h.strip().lower() for h in raw.split(",") if h.strip())
    return listed or _local_host_names()


def _host_port(netloc_or_url: str) -> tuple:
    """(hostname, port) of an Origin URL or a bare Host header; (None, None)
    when unparseable. Hostnames come back lowercased and un-bracketed."""
    try:
        parts = urllib.parse.urlsplit(netloc_or_url)
        return parts.hostname, parts.port
    except ValueError:
        return None, None


def _lan_origin_refusal(origin: str | None, host_header: str) -> str | None:
    """Why a mutating LAN request is refused on its Origin/Host, or None."""
    allowed = _allowed_hosts()
    host, port = _host_port("//" + (host_header or ""))
    if not host or not (_is_loopback_host(host) or host in allowed):
        return (f"Host {host_header!r} is not this machine "
                f"(accepted: loopback, {', '.join(sorted(allowed)) or 'none'}).")
    if origin:
        o_host, o_port = _host_port(origin)
        if not o_host or not (_is_loopback_host(o_host) or o_host in allowed):
            return "Cross-origin request refused (not this machine's address)."
        if (o_host, o_port) != (host, port):
            return "Origin does not agree with the Host header."
    return None


# Headers a reverse proxy adds to say who the real client is. Their PRESENCE on
# a request whose TCP peer is loopback is the tell that matters — see
# `_peer_is_local_admin`.
_FORWARDED_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded")


def _trust_loopback_peer(env=None) -> bool:
    """Whether a loopback TCP peer may be believed to be the local admin.

    OFF by default under UI_LAN, and that default is the whole point. The
    previous rule inferred "a proxy is in front" from a forwarded header being
    present — which catches the nginx block that sends only `X-Real-IP`, but
    NOT the far more common `location / { proxy_pass ...; }` that sends no
    forwarded header at all. That config still read as the local admin, so the
    failure mode stayed a silent opening rather than a refusal.
    Presence cannot be the signal, because absence is the dangerous case.

    So it is opt-in: `run-ui.sh --lan` sets it, because that IS someone at
    the machine; a systemd unit behind a proxy does not, and the worst that
    costs is walking to the box to press Reset. The worst the old default cost
    was a stranger pressing it."""
    env = os.environ if env is None else env
    return (env.get(UI_TRUST_LOOPBACK_PEER_ENV) or "").strip().lower() in _TRUTHY


def _peer_is_local_admin(request) -> bool:
    """Whether this request came from someone sitting at THIS machine.

    `_peer_is_loopback` alone answers that only when nothing is proxying. Put
    nginx in front — the natural way to give a LAN run HTTPS, and what the
    hosted deployment in flake.nix does — and the proxy becomes the TCP peer, so
    every request looks like 127.0.0.1 and the loopback-only routes open to
    anyone who can reach the proxy: reset (snapshot-then-wipe), a pipeline run,
    the onboarding route that writes repository SECRETS, the template update
    that pushes to origin. uvicorn rewrites the peer from `X-Forwarded-For`, so
    a correctly configured proxy is safe — but the common hand-written nginx
    block sets only `X-Real-IP`, which uvicorn does not read, and then nothing
    fails: the UI works perfectly and is wide open.

    So a forwarded header PRESENT on a loopback peer is treated as remote. If
    the header had been honoured, the peer would not be loopback; that it still
    is means the hop was not trusted (or every hop was), and either way the TCP
    peer is a proxy rather than this machine. The rule costs one real case —
    someone browsing the vhost from a browser on the server itself — which gets
    a 403 naming the direct port, and buys the failure mode being a refusal
    instead of a silent opening."""
    if not _trust_loopback_peer():
        return False
    # Belt and braces for a deployment that opts in AND proxies: if a forwarded
    # header is present the peer would not still be loopback had it been
    # honoured, so the hop was untrusted and the peer is a proxy.
    return _peer_is_loopback(request) and not any(
        h in request.headers for h in _FORWARDED_HEADERS)


def _peer_is_loopback(request) -> bool:
    """Whether the TCP peer is this machine. An unparseable or missing peer
    address counts as remote — the rule fails closed."""
    client = request.client
    if client is None:
        return False
    try:
        ip = ipaddress.ip_address(client.host)
    except ValueError:
        return client.host in _LOOPBACK_HOSTS
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def _basic_auth_ok(request) -> bool:
    """HTTP Basic against UI_PASSWORD (any username). An empty UI_PASSWORD
    refuses everything: LAN mode without a password is not a mode."""
    expected = (os.environ.get(UI_PASSWORD_ENV) or "").encode("utf-8")
    scheme, _, credential = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic" or not credential.strip():
        return False
    try:
        decoded = base64.b64decode(credential.strip(), validate=True)
    except (ValueError, binascii.Error):
        return False
    _, _, password = decoded.partition(b":")
    return bool(expected) and secrets.compare_digest(password, expected)


def _remote_owner(env=None) -> str:
    """The configured owner's GitHub login, stripped; "" when owner mode is off."""
    env = os.environ if env is None else env
    return (env.get(UI_REMOTE_OWNER_ENV) or "").strip()


def _remote_owner_refusal(env=None) -> str | None:
    """Why this process must not start with the UI_REMOTE_OWNER it was given,
    or None. Each case is a deployment mistake that would otherwise run with
    rights nobody meant to grant, or refuse the owner with no hint why."""
    env = os.environ if env is None else env
    owner = _remote_owner(env)
    if not owner:
        return None
    if not _lan_enabled(env):
        return (f"{UI_REMOTE_OWNER_ENV} is set but {UI_LAN_ENV} is not. Owner mode "
                "trusts a signed-in login, and only LAN mode checks the password a "
                f"signing-in proxy sends: set {UI_LAN_ENV}=1 and {UI_PASSWORD_ENV}, "
                f"or unset {UI_REMOTE_OWNER_ENV}.")
    if _trust_loopback_peer(env):
        return (f"{UI_REMOTE_OWNER_ENV} and {UI_TRUST_LOOPBACK_PEER_ENV} are both set. "
                "Owner mode sits behind a proxy, where every peer is loopback, so "
                "loopback trust would hand the admin routes to anyone who can sign "
                f"in: unset {UI_TRUST_LOOPBACK_PEER_ENV}.")
    if not _GITHUB_LOGIN_RE.fullmatch(owner):
        return (f"{UI_REMOTE_OWNER_ENV}={owner!r} is not a GitHub login (letters, "
                "digits and hyphens, not starting or ending with a hyphen, 39 "
                "characters at most).")
    return None


def _is_remote_owner(request) -> bool:
    """Whether this request came through the board owner's own sign-in: owner
    mode is on, the password checks out, and exactly one X-Millhand-Login
    header names the owner. Exactly one, because the proxy sets its own over
    the client's, and two means something in between did not."""
    owner = _remote_owner()
    if not owner or not _lan_enabled() or not _basic_auth_ok(request):
        return False
    logins = request.headers.getlist(OWNER_LOGIN_HEADER)
    if len(logins) != 1:
        return False
    login = logins[0].strip()
    return bool(login) and login.lower() == owner.lower()


def _caller_may(request, method: str, path: str) -> bool:
    """Whether the peer rule lets THIS caller make a `method` request to the
    route path `path`. The one predicate behind both the guard and
    /api/capabilities' `mode.hide`, so the page cannot offer a control the
    guard refuses, or hide one it allows. Outside UI_LAN there is no peer rule
    (the localhost guard is about the browser's Origin, not the caller). A read
    is judged by its route's template, which is what _LOCAL_ONLY_READS holds."""
    if not _lan_enabled():
        return True
    if method in _SAFE_METHODS:
        return (path not in _LOCAL_ONLY_READS or _peer_is_local_admin(request)
                or (path in _OWNER_READS and _is_remote_owner(request)))
    if path in _LAN_MUTABLE or _peer_is_local_admin(request):
        return True
    return (method, path) in _OWNER_MUTABLE and _is_remote_owner(request)


def _caller_kind(request) -> str:
    """local (no UI_LAN), admin, owner or lan — the kinds the LAN section
    above describes, in the order a request is recognised as one."""
    if not _lan_enabled():
        return "local"
    if _peer_is_local_admin(request):
        return "admin"
    if _is_remote_owner(request):
        return "owner"
    return "lan"


def _peer_refusal(method: str, path: str, template: str | None = None) -> str:
    """The 403 detail for a request the peer rule refused: `path` as sent,
    `template` the route it matched (a read is judged by it). Under owner mode
    it is one plain sentence, because the reader is then a signed-in person,
    and nothing about loopback or the port is true there: owner mode refuses to
    start beside loopback trust, so no peer is the admin and the port refuses
    exactly as the proxy does. A request the owner could have made says so,
    for a read as for a change. Otherwise the reader is whoever started the
    server, and the LAN half is built from _LAN_MUTABLE, so it cannot
    contradict the set."""
    template = template or path
    if _remote_owner():
        if ((method, template) in _OWNER_MUTABLE
                or (method in _SAFE_METHODS and template in _OWNER_READS)):
            return ("Only this board's owner can do that, and this sign-in isn't "
                    "theirs. If it should be, ask whoever runs this server.")
        return "That isn't available on the hosted board."
    allowed = ", ".join(sorted(_LAN_MUTABLE))
    return (f"{path} is loopback-only. From the LAN this UI allows: {allowed}. "
            "(If you are on the server itself, use the port directly rather than "
            "the proxy.)")


try:
    from starlette._utils import get_route_path as _starlette_route_path
except ImportError:  # a Starlette from before it stripped root_path to route
    _starlette_route_path = None


def _route_path(scope) -> str:
    """The path the router matches routes on. Not request.url.path, which is
    rebuilt from the Host header, and not scope["path"] alone, which still
    carries a configured root_path the router strips: the guard must judge the
    route that will run, under every spelling that reaches it."""
    return _starlette_route_path(scope) if _starlette_route_path else scope["path"]


def _route_template(scope) -> str | None:
    """The path template of the route the router will hand `scope` to
    ("/api/handoff/role-prompt/{num}"), found the way the router finds it — the
    first full match, else the first partial one — or None for none."""
    partial = None
    for route in app.router.routes:
        match, _ = route.matches(scope)
        if match is Match.FULL:
            return getattr(route, "path", None)
        if match is Match.PARTIAL and partial is None:
            partial = route
    return getattr(partial, "path", None)


@app.middleware("http")
async def _same_origin_guard(request, call_next):
    if not _lan_enabled():
        if request.method in _MUTATING_METHODS:
            origin = request.headers.get("origin")
            if origin and not _is_loopback_origin(origin):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Cross-origin request refused (this UI is localhost-only)."},
                )
        elif not _is_loopback_host(_host_port("//" + request.headers.get("host", ""))[0] or ""):
            # A web page whose name has been pointed at this machine (DNS rebinding) reads
            # these as its own origin's: the person's answers and résumé.
            if _route_template(request.scope) in _LOCAL_ONLY_READS:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Open this page at http://localhost or http://127.0.0.1 to see this."},
                )
        return await call_next(request)
    # LAN mode: password first (a 401 must not leak which routes exist); then a
    # read meets only the peer rule's local-only reads, and anything else the
    # Origin/Host rule and then the peer rule for everything but the board.
    if not _basic_auth_ok(request):
        return JSONResponse(
            status_code=401,
            content={"detail": "This UI is on the LAN — sign in with UI_PASSWORD."},
            headers={"WWW-Authenticate": _AUTH_CHALLENGE},
        )
    method, path = request.method, _route_path(request.scope)
    if method in _SAFE_METHODS:
        template = _route_template(request.scope) or path
        if not _caller_may(request, method, template):
            return JSONResponse(status_code=403,
                                content={"detail": _peer_refusal(method, path, template)})
        return await call_next(request)
    why = _lan_origin_refusal(request.headers.get("origin"), request.headers.get("host", ""))
    if why:
        return JSONResponse(status_code=403, content={"detail": why})
    if not _caller_may(request, method, path):
        return JSONResponse(status_code=403,
                            content={"detail": _peer_refusal(method, path)})
    return await call_next(request)


# Defined AFTER the guard on purpose: each @app.middleware wraps the ones
# defined before it, so this one also stamps the guard's own 401s and 403s.
# Reports are written by a model from untrusted postings and inserted with
# innerHTML, and the page reaches routes that spend; with no inline script
# allowed, an injected <img onerror=…> or <script> in a report runs nothing.
# style-src keeps 'unsafe-inline' because onboard.html and app.js's templates
# carry style attributes. tests/test_app_server.py::TestSecurityHeaders scans
# static/ so the policy stays true of the page.
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
# nosniff makes a browser refuse a script or stylesheet served under any other
# type, and Python's mimetypes reads the Windows registry, where some machines
# map .js to text/plain. The page's own two kinds of file are pinned so the
# header cannot leave a blank page on exactly those machines.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")


@app.middleware("http")
async def _security_headers(request, call_next):
    response = await call_next(request)
    for name, value in _SECURITY_HEADERS.items():
        response.headers[name] = value
    return response


# A route that raises never reaches the middleware above on its way out:
# Starlette places every app middleware inside ServerErrorMiddleware, which
# sends the 500 itself, from this handler. So the headers are set here too, or
# the one response nothing planned for would be the one without them.
@app.exception_handler(Exception)
async def _server_error(request, exc):
    return PlainTextResponse("Internal Server Error", status_code=500,
                             headers=_SECURITY_HEADERS)


if _lan_enabled():
    if not (os.environ.get(UI_PASSWORD_ENV) or ""):
        raise SystemExit(
            f"{UI_LAN_ENV} is set but {UI_PASSWORD_ENV} is empty. LAN mode puts the "
            "UI on every interface, so it refuses to start without a password: set "
            f"{UI_PASSWORD_ENV} in .env (or export it) and start again."
        )
if (_owner_refusal := _remote_owner_refusal()):
    raise SystemExit(_owner_refusal)
if _lan_enabled():
    print(f"[ui] LAN mode: Basic auth on every request; accepted hosts: "
          f"{', '.join(sorted(_allowed_hosts())) or '(none — set ' + UI_ALLOWED_HOSTS_ENV + ')'}"
          f" plus loopback; from the LAN only {', '.join(sorted(_LAN_MUTABLE))} may change state.")
    if _remote_owner():
        print(f"[ui] Owner mode: a request signed in as {_remote_owner()} "
              f"({OWNER_LOGIN_HEADER}) may also make "
              f"{', '.join(f'{m} {p}' for m, p in sorted(_OWNER_MUTABLE))}, and read "
              f"{', '.join(sorted(_OWNER_READS))}.")


@app.get("/api/jobs")
def list_jobs() -> JSONResponse:
    """Return tracker rows as JSON. Prefers the merged applications.md, falls
    back to raw tracker-additions when the merge step hasn't run. Overlays any
    un-pushed status overrides so the board reflects pending edits across page
    reloads. Response: {"rows": [...], "source": ..., "pending": N}."""
    payload = data.load_jobs(_career_ops())
    payload["pending"] = len(state_sync.effective_statuses(payload["rows"]))
    packets.flag(_career_ops(), payload["rows"])     # by the status just laid over them
    application_card.flag(_career_ops(), payload["rows"], lambda row: _application_task(_application_key(row)) is not None)
    return JSONResponse(payload)


def _resolve_row(num, company: str | None = None, role: str | None = None,
                 url: str | None = None, req: str | None = None, *,
                 rows: list[dict] | None = None, again: str = "set the status again",
                 overlaid: bool = False) -> dict:
    """The tracker row a request from the board means: the row numbered `num`,
    checked against the company, role, posting URL and req id the board showed
    for it (data.target_row), or 409. A tab left open across a Refresh holds
    numbers the Refresh has since given to other rows, so a number alone would
    mark, or build and pay for a kit for, a stranger's row. The sentence asks
    the page to reload and the person to do it `again`. `rows`, when given,
    are judged as they are; otherwise the tracker is read, and `overlaid`
    reads it as the board shows it (state_sync.effective_statuses: the pending
    and pushed status overlays applied, a lifted evaluator Skip with them) for a
    reader that judges by its status (an apply kit); a status write judges
    the tracker's own row."""
    if rows is None:
        rows = data.load_jobs(_career_ops())["rows"]
        if overlaid:
            state_sync.effective_statuses(rows)
    row = data.target_row(rows, num, company, role, url, req)
    if row is None:
        raise HTTPException(
            status_code=409,
            detail="The board changed since this page loaded (a Refresh brought new roles) — "
                   f"it has been reloaded; {again}.",
        )
    return row


@app.post("/api/status")
def set_status(change: StatusChange) -> JSONResponse:
    """Record a pending status change (from a kanban drag). Doesn't touch any
    file or the cloud yet — that happens on push. Validates against the
    canonical states so a typo can't poison the tracker, and refuses (409) a
    row the board's number and identity no longer name, rather than mark
    another."""
    states = data.canonical_states()
    if change.status not in states:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown status {change.status!r}. Valid: {', '.join(states)}",
        )
    rows = data.load_jobs(_career_ops())["rows"]
    row = _resolve_row(change.num, change.company, change.role, change.url, change.req,
                       rows=rows)
    # A write on a row whose newest mark is the re-check's Closed one carries a
    # by-hand mark, so the decision reads as a person's downstream (#163) —
    # bridge keeps deduping the role and the merge does not bounce it.
    note = data.by_hand_note_for(row.get("notes", ""), change.status)
    # Through the locked read/modify/write accessor so a concurrent push or
    # recheck discard can't lose this drag (or be lost by it), and anchored to
    # the row's identity so the next Refresh's renumbering cannot move it.
    data.record_row_status(rows, row, change.status, note=note or None)
    return JSONResponse({"ok": True, "pending": len(data.load_status_overrides())})


def _sync(core) -> JSONResponse:
    """Run a state_sync core against the local install and answer as the route
    always has: its result under "ok", a SyncError as the same HTTPException."""
    try:
        return JSONResponse({"ok": True, **core(_career_ops_local())})
    except state_sync.SyncError as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from e


def _recheck_busy(doing: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=f"A liveness re-check is in progress. Wait for it to finish — {doing} now "
               "would overwrite the marks it is writing.")


@contextlib.contextmanager
def _no_other_tracker_writer(doing: str):
    """Held by Refresh and Push for their whole run: 409 while another writer
    of applications.md is in flight here — another Refresh or Push, a local
    run (its subprocess), a liveness re-check sweep, a work-order build, or an
    Add-Job between minting its numbers and merging its row. Each replaces the
    tracker from a read it made earlier, and so does a sync, so one landing
    between the other's read and write erases what the other wrote: a merge,
    the re-check's marks, or a status a Push saved on a role only this board
    has (#234; that last is also put back by the next pull,
    state_sync.SAVED_OVERRIDES_FILE).

    REFUSED rather than queued: `with _recheck_lock` would block the request
    for as long as the other writer runs (a drain is minutes, a pull's download
    up to five), and the caller is a browser — a hung tab says nothing, a 409
    says come back. And each refusal names the writer actually in flight.
    _recheck_lock is held for the whole sync, and otherwise only for the
    instant a re-check takes to mark itself running (its progress has a lock of
    its own, _recheck_state_lock, so a status poll never waits on a sync): a
    sync that cannot take it is therefore told another sync is running
    (state_sync.SYNC_BUSY), not that a re-check is — which is what the hourly
    Refresh's every collision with a person's Push used to say, with no
    re-check anywhere. A sweep in flight does not hold the lock, so `running`
    is asked once it is held; and since recheck_liveness marks itself running
    under it, taken without waiting, no sweep can start meanwhile, and one
    asked for during a sync is refused rather than left hanging.

    The local run, the work-order build and the Add-Job are asked only AFTER
    this sync has counted itself in _tracker_syncs (_no_add_job_in_flight),
    and each of them counts itself first and then asks about _tracker_syncs:
    set, then check, from both sides, so two asked for together cannot both
    go ahead — one sees the other, or each sees the other and both are
    refused. Lock order: this one's non-blocking acquire, then _add_job_lock
    briefly, then the others' locks one at a time; nothing takes _add_job_lock
    and then waits on _recheck_lock."""
    global _sync_in_flight
    if not _recheck_lock.acquire(blocking=False):
        if _sync_in_flight:
            raise HTTPException(status_code=409, detail=state_sync.SYNC_BUSY)
        raise _recheck_busy(doing)
    _sync_in_flight = True
    try:
        if _recheck_running():
            raise _recheck_busy(doing)
        with _no_add_job_in_flight():
            _refuse_during_local_run(f"A local pipeline run is in progress. Wait for it to "
                                     f"finish — {doing} now would overwrite what it writes to "
                                     f"the tracker.")
            if _handoff_running():
                raise HTTPException(
                    status_code=409,
                    detail=f"A work-order build is in progress. Wait for it to finish — {doing} "
                           "now would overwrite the outcomes it writes to the tracker.")
            yield
    finally:
        _sync_in_flight = False
        _recheck_lock.release()


@app.post("/api/push-status")
def push_status() -> JSONResponse:
    """Push pending status changes to the cloud tracker via the edit-tracker
    workflow — `state_sync.push_pending`, which pulls the latest artifact into
    the local tracker first so the overrides resolve against current cloud
    numbers, and saves a change to a role the cloud lacks into the local
    tracker instead. Offline (no runs / gh error) → resolves against the last
    pulled cloud tracker. Behind the same guards as Refresh, since it writes
    the tracker as Refresh does and then some."""
    with _no_other_tracker_writer("pushing"):
        return _sync(state_sync.push_pending)


# Where a report's own posting URL travels: the body is the report's HTML.
POSTING_URL_HEADER = "X-Posting-Url"


@app.get("/api/reports/{report_num}", response_class=HTMLResponse)
def get_report(report_num: str) -> HTMLResponse:
    """Return a single report rendered to HTML, looked up by its number, with
    the posting its header names (`report_header_url`) in POSTING_URL_HEADER:
    what "Open posting" opens for a row whose Notes hold no URL (#256). A
    report the cloud's tracker links and this install does not have yet is a
    404 that says so in a sentence (`not_here_yet`), which the report pane
    shows: on a board attached mid-history that is most rows until an Export
    Reports run is applied (state_sync.backfill_reports), and "not found"
    reads as lost."""
    reports_dir = _career_ops() / "reports"
    report_file = data.find_report_file(reports_dir, report_num)
    if report_file is None:
        if state_sync.cloud_links_report(report_num):
            return JSONResponse(status_code=404, content={
                "detail": state_sync.REPORT_NOT_HERE_YET, "not_here_yet": True})
        raise HTTPException(status_code=404, detail=f"No report found for #{report_num}")
    url = report_header_url(report_file.read_text(encoding="utf-8"))
    # Percent-encoded, what is encoded already left alone: a header is latin-1,
    # and a URL a model wrote need not be.
    return HTMLResponse(data.render_report_html(report_file), headers={
        POSTING_URL_HEADER: urllib.parse.quote(url, safe=string.punctuation)} if url else None)


@app.get("/api/health")
def health(request: Request) -> dict:
    """Basic readiness probe — confirms where the UI reads data from (always the
    local install now) and whether the tracker exists yet. Where is a path on
    this server's disk, so only the person at the machine is told it: a LAN
    viewer or a hosted board's owner gets the rest (no page reads the path)."""
    apps_md = _career_ops() / "data" / "applications.md"
    body = {"status": "ok"}
    if _caller_kind(request) in ("local", "admin"):
        body["career_ops"] = str(_career_ops())
    body["applications_md_exists"] = apps_md.exists()
    return body


def _sends_on_refresh() -> bool:
    return (os.environ.get(state_sync.PUSH_ON_REFRESH_ENV) or "").strip().lower() in _TRUTHY


@app.post("/api/refresh")
def refresh() -> JSONResponse:
    """Wrapper over state_sync.refresh, which also sends the changes waiting here
    when PUSH_ON_REFRESH says so, behind _no_other_tracker_writer (which
    holds _no_add_job_in_flight): it is the route a REMOTE user can reach, and mid-run
    sync_pulled_tracker would replace the tracker wholesale and rename report
    files under the subprocess minting new ones — the numbering collision
    _refuse_during_local_run exists to prevent — mid-sweep it drops the
    Discarded marks written so far, and between an Add-Job minting its numbers
    and merging its row it collides with those numbers (_add_job_running)."""
    with _no_other_tracker_writer("refreshing"):
        return _sync(lambda career_ops: state_sync.refresh(career_ops, send=_sends_on_refresh()))


@app.post("/api/run")
def run_pipeline(request: Request) -> JSONResponse:
    """Start the copy's daily run on GitHub (▶ Run now) and return at once —
    the run executes there; a Refresh after it pulls the results. Readiness
    first (features.run_daily_gaps: 503 with its sentence), then
    state_sync.run_daily, which refuses while a run of the pipeline-state
    group is in the way (409, with `busy` — each run's workflow, status, start
    and link, for the page to say when) and when the runs cannot be listed
    (502, nothing started). A hosted owner never sees gh's text: it goes to
    the log, and they get a sentence saying who can fix it; locally gh's text
    is the answer, as it always was."""
    owner = _caller_kind(request) == "owner"
    blocker = features.first_blocker(features.run_daily_gaps(hosted=owner))
    if blocker:
        raise HTTPException(status_code=503, detail=blocker.message)
    try:
        return JSONResponse({"ok": True, **state_sync.run_daily()})
    except state_sync.SyncError as e:
        if e.status == 409:
            return JSONResponse(status_code=409, content={"detail": e.detail, "busy": e.busy})
        if not owner:
            raise HTTPException(status_code=e.status, detail=e.detail) from e
        print(f"[ui] Run: {e.detail}")
        raise HTTPException(status_code=e.status,
                            detail=_run_problem(e.__cause__, _OWNER_RUN_FAILED)) from e


@app.get("/api/run/status")
def run_status() -> JSONResponse:
    """What ▶ Run now would find (state_sync.run_status: the runs in its way
    with the sentence it would be refused with, and the newest finished
    daily's times and minutes), with the account's monthly Actions minutes,
    so the page can say what a run costs before it asks. One gh call, made
    only when the button is pressed: nothing polls it. An open read, so on a
    hosted board every caller gets the sentence, not only the owner."""
    try:
        status = state_sync.run_status()
    except gh.GhError as e:
        if not _remote_owner():
            raise HTTPException(status_code=502, detail=str(e)) from e
        print(f"[ui] Run status: {e}")
        raise HTTPException(status_code=502,
                            detail=_run_problem(e, _OWNER_RUN_STATUS_FAILED)) from e
    return JSONResponse({**status, "monthly_minutes": MONTHLY_MINUTES})


@app.get("/api/template/status")
def template_status() -> JSONResponse:
    """Whether the maintainer's template has updates this copy, or the clone this
    UI runs from, doesn't have yet. Drives the UI's 'update available' badge.
    Read-only."""
    try:
        return JSONResponse(self_update.update_available(ROOT))
    except gh.GhError as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.post("/api/template/update")
def template_update() -> JSONResponse:
    """Pull the template's latest main into the local clone and push to origin —
    updating both the local UI and the cloud copy. 409 on a merge conflict, whose
    detail says how to resolve it by hand (the clone is left as it was)."""
    result = self_update.apply_update(ROOT)
    if result.get("ok"):
        return JSONResponse(result)
    raise HTTPException(status_code=409 if result.get("conflict") else 500,
                        detail=result.get("error", "update failed"))


class ResetRequest(BaseModel):
    confirm: str = ""
    clear_cloud: bool = True


@app.post("/api/reset")
def reset_search(req: ResetRequest) -> JSONResponse:
    """Start over: snapshot then wipe the job-search state (tracker, history,
    reports, queue, batch, outputs, UI overlays), keeping setup + system code.
    Requires confirm == "RESET" so it can't fire by accident. With clear_cloud,
    also delete the cloud Actions state cache (best-effort) so a Refresh / next
    run can't restore the old history."""
    if req.confirm != "RESET":
        raise HTTPException(status_code=400, detail='Type "RESET" to confirm — nothing was reset.')
    _refuse_during_local_run()   # a wipe mid-run would race the pipeline's writes

    ui_root = state_sync.UI_CACHE.parent     # .ui-cache/ (UI_CACHE is .ui-cache/latest)
    backup = ui_root / "backups" / f"reset-{datetime.datetime.now():%Y%m%d-%H%M%S}"
    # Never beside a Refresh or Push (the hourly one included): a pull that read
    # the tracker before the wipe would write it back — old local-only rows and
    # all — with the cloud tracker copy and the override files after it.
    try:
        with state_sync.one_sync_at_a_time():
            summary = reset.reset_job_search(_career_ops_local(), ROOT, ui_root, backup)
    except state_sync.SyncError as e:
        raise HTTPException(status_code=e.status,
                            detail="A Refresh or Push is running — wait for it to finish; "
                                   "nothing was reset.") from e
    if req.clear_cloud:
        try:
            summary["cloud"] = reset.clear_cloud_caches()
        except gh.GhError as e:
            summary["cloud_error"] = str(e)   # local reset still succeeded
    return JSONResponse({"ok": True, **summary})


# ── local pipeline run ──────────────────────────────────────────────────────

class LocalRunRequest(BaseModel):
    passes: str = "all"        # "all" | "easy-only" | "no-easy"
    evaluate: bool = True


@app.post("/api/run-local")
def run_local(req: LocalRunRequest) -> JSONResponse:
    """Start a local pipeline run (orchestrate.py subprocess). Single-flight:
    409 when one is already running. Poll /api/run-local/status for progress;
    on success the fresh local results show on the next loadJobs()."""
    if req.passes not in local_run.VALID_PASSES:
        raise HTTPException(status_code=400, detail=f"unknown passes value: {req.passes}")
    # A pipeline run rewrites the tracker wholesale; a recheck sweep edits it
    # concurrently. Refuse to overlap (recheck refuses during a run too).
    if _recheck_running():
        raise HTTPException(status_code=409,
                            detail="A liveness re-check is in progress. Wait for it to "
                                   "finish — both write the tracker.")
    # Same for a work-order build: it reads the tracker (and may be tailoring
    # for minutes) — the mirror of handoff_build's _refuse_during_local_run.
    if _handoff_running():
        raise HTTPException(status_code=409,
                            detail="A work-order build is in progress. Wait for it to "
                                   "finish — the pipeline run would rewrite the tracker under it.")
    # And an Add-Job: both mint report and tracker numbers from disk, and the
    # one in flight has minted its own before its report exists to be counted
    # — the mirror of _add_job_preflight's _refuse_during_local_run. The check
    # and the start share the slot's lock, and _claim_add_job asks about a
    # local run under it too, so a run and an evaluation asked for together
    # cannot both pass: each sees the other or is seen by it. A Refresh or a
    # Push is asked here too, by the count it raises under this lock before it
    # asks about a local run (_no_other_tracker_writer), so a run and a sync
    # asked for together cannot both go ahead either. Starting is a
    # process spawn, so the lock is held for milliseconds — except when Run is
    # pressed while a Cancel waits for the run it stopped to exit: start()
    # waits on local_run's lock for that, up to local_run.cancel's 10 s, and
    # Add-Job's status polls, Refresh and Push wait on this one meanwhile.
    # Nothing takes the two locks the other way round, so it is a wait, not a
    # deadlock, and a rare one.
    with _add_job_lock:
        if _add_job_running is not None:
            raise HTTPException(status_code=409, detail=_SYNC_DURING_ADD_JOB)
        if _tracker_syncs:
            raise HTTPException(status_code=409, detail=_BOARD_SYNCING)
        try:
            state = local_run.start({"passes": req.passes, "evaluate": req.evaluate})
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e))
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"could not start the pipeline: {e}")
    # NB: status()'s own "ok" field means "run succeeded" (None while running) —
    # the request-level acknowledgement gets its own key.
    return JSONResponse({"started": True, **state})


@app.get("/api/run-local/status")
def run_local_status() -> JSONResponse:
    return JSONResponse(local_run.status())


@app.post("/api/run-local/cancel")
def run_local_cancel() -> JSONResponse:
    return JSONResponse(local_run.cancel())


# ── local search-config override ────────────────────────────────────────────
# A full standalone search config for LOCAL runs (config/search.local.yml) that
# diverges from the cloud-shared config/search.yml. orchestrate.py auto-prefers
# it when present (resolve_search_config), so both the UI "Run" button and CLI
# runs use it; the cloud is untouched (the daily decodes SEARCH_CONFIG_B64 into
# search.yml and never sees this gitignored file). The UI seeds the editor from
# search.yml so "full replacement" starts from the current cloud config.
# The filenames come from pipeline.search_config, the stdlib leaf that owns
# "which search config is in effect" (#180 moved them out of orchestrate, which
# pulls jobspy transitively and this UI process must not import).
def _local_search_path() -> Path:
    return ROOT / LOCAL_SEARCH_CONFIG


class LocalSearchConfig(BaseModel):
    content: str


def _search_entries(parsed) -> list | None:
    """The per-search mappings pipeline.scrape.load_searches would yield, or None
    if the shape is invalid.

    Which key holds them (a `searches:` list, or the legacy single `search:`) is
    onboard.search_entries — the one app-side mirror of load_searches, which is
    itself unimportable here (jobspy). This adds only the VALIDITY rule the save
    endpoint needs on top: at least one entry, every entry a mapping. The
    pipeline reads dict fields off each, so a scalar/null entry or an empty list
    would crash the next run, not no-op."""
    entries = onboard.search_entries(parsed)
    if not entries or not all(isinstance(e, dict) for e in entries):
        return None
    return entries


@app.get("/api/local-search")
def local_search_get() -> JSONResponse:
    """Return the local override if present, else seed the editor with the
    cloud-shared search.yml so the user edits a full copy. `active` is whether an
    override file exists (i.e. what local runs will actually use)."""
    local = _local_search_path()
    if local.exists():
        return JSONResponse({"active": True, "content": local.read_text(encoding="utf-8"),
                             "path": "config/search.local.yml"})
    shared = ROOT / SHARED_SEARCH_CONFIG
    content = shared.read_text(encoding="utf-8") if shared.exists() else ""
    return JSONResponse({"active": False, "content": content, "path": "config/search.local.yml"})


@app.post("/api/local-search")
def local_search_set(req: LocalSearchConfig) -> JSONResponse:
    """Validate and write the local override. Rejects anything that wouldn't load
    as a search config so the next run can't choke on a broken file — including a
    non-mapping or empty search entry, which would crash scrape, not no-op —
    anything that would scrape nothing because every pass names retired boards,
    and any pass combining options JobSpy refuses together."""
    import yaml
    try:
        parsed = yaml.safe_load(req.content)
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail=f"Not valid YAML: {e}")
    entries = _search_entries(parsed)
    if entries is None:
        raise HTTPException(status_code=400,
                            detail="Config must have a non-empty `searches:` list of search "
                                   "mappings (or a single legacy `search:` mapping).")
    # resolve_sites is the rule the scraper itself applies per pass (including
    # "no `sites` key inherits the supported boards"), so what we reject here and
    # what we warn about can't drift from what the next run actually does.
    resolved = [resolve_sites(e) for e in entries]
    if not any(kept for kept, _ in resolved):
        raise HTTPException(
            status_code=400,
            detail=f"No pass names a supported board, so this config would scrape "
                   f"nothing. Supported: {', '.join(SUPPORTED_SITES)}.")
    # JobSpy's mutual-exclusion rule, run rather than restated — the same
    # pipeline.sites predicate the scraper applies, so neither can drift from the
    # other about which passes break it.
    #
    # The CONSEQUENCE deliberately differs, and this is the one place that
    # divergence lives (#126). A run degrades per board — scrape.resolve_pass_sites
    # drops the board the pass conflicts on and searches the rest. This refuses the save outright,
    # for any conflicting board, because a conflict is repairable while the
    # config is still on screen and repairing it beats degrading it — split the
    # pass in two and BOTH boards search both filters, where saving it costs the
    # Indeed half permanently and the user learns that only from a log line. An
    # unsupported board is warned about rather than refused precisely because it
    # is not repairable; that is the asymmetry, not an inconsistency.
    #
    # It is also one-directional: on THIS rule, everything the endpoint accepts is
    # a config the next run acts on exactly as written. Scoped to this rule on
    # purpose — an unsupported board saves with a warning and is then stripped by
    # the run, so the endpoint is not globally stricter, it is stricter where the
    # user can still do something about it. The runtime's degradation exists for
    # the configs that never come through here — a stale SEARCH_CONFIG_B64, a
    # hand-edited search.yml.
    #
    # unreadable_options first: a value jobspy would reject aborts the scrape
    # stage outright — no board survives it, so a run skips the whole pass —
    # and saving one breaks this endpoint's promise that what it accepts is a
    # config the next run can load.
    conflicts = [
        c for c in (unreadable_options(e) or limitation_conflict(e) for e in entries) if c
    ]
    if conflicts:
        raise HTTPException(status_code=400, detail=" ".join(conflicts))
    local = _local_search_path()
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(req.content, encoding="utf-8")
    # Saved, but say so if some boards will be ignored — otherwise the run just
    # quietly returns fewer rows than the config implies. Order first seen,
    # de-duplicated across passes.
    notes = []
    dropped = list(dict.fromkeys(name for _, names in resolved for name in names))
    if dropped:
        notes.append("these boards are not supported and will be ignored: "
                     f"{', '.join(dropped)}")
    # A pass can lose every board without naming an unsupported one — `sites: []`
    # resolves to nothing at all — so it would be skipped at run time with the
    # board list above empty and the user told nothing was wrong.
    skipped = [str(e.get("name") or "unnamed")
               for e, (kept, _) in zip(entries, resolved) if not kept]
    if skipped:
        notes.append("these passes name no supported board and will be skipped: "
                     f"{', '.join(skipped)}")
    warning = f"Saved, but {'; '.join(notes)}." if notes else None
    return JSONResponse({"ok": True, "active": True, "warning": warning})


@app.delete("/api/local-search")
def local_search_delete() -> JSONResponse:
    """Remove the override so local runs fall back to the cloud-shared config.
    Idempotent — a no-op when no override exists."""
    _local_search_path().unlink(missing_ok=True)
    return JSONResponse({"ok": True, "active": False})


# ── tracker liveness re-check ───────────────────────────────────────────────
# A background sweep that re-checks every Evaluated tracker role's liveness and
# marks closed ones Discarded — the UI counterpart of orchestrate's
# --recheck-liveness. Single-flight (one sweep at a time) and refused while a
# local pipeline run holds the tracker, since both mutate applications.md.
#
# Two locks. _recheck_lock keeps a sweep and a sync apart: a Refresh or a Push
# holds it for its whole run (_no_other_tracker_writer), and a sweep marks
# itself running under it. _recheck_state_lock guards the progress dict alone,
# for the status poll, the sweep's progress reports and those two checks: the
# page asks for the status on every load, hosted boards included, and asked
# under _recheck_lock it waited for a whole pull's download. _sync_in_flight is
# whether a sync holds _recheck_lock, for the refusal a second sync is given.
_recheck_lock = threading.Lock()
_recheck_state_lock = threading.Lock()
_recheck_state: dict = {}
_sync_in_flight = False


def _recheck_running() -> bool:
    with _recheck_state_lock:
        return bool(_recheck_state.get("running"))


def _recheck_idle() -> dict:
    return {"running": False, "started_at": None, "checked": 0, "total": None,
            "discarded": 0, "unconfirmed": 0, "throttled": 0, "deferred": 0,
            "unverifiable": 0, "indeed_unchecked": 0, "dead": [], "done": False,
            "ok": None, "error": None}


_RECHECK_RUNNING = "A liveness re-check is already running."
# What the status poll says of a sweep that failed, on a hosted board: the poll
# is an open read, so anyone with the password sees it, and the exception's own
# text goes to the log. It claims nothing was kept: a sweep can fail before it
# checks a role, and the cycle that fails loses its own verdicts (recheck.drain
# keeps completed cycles only). What was kept — the Discards already written —
# the page adds from the poll's `discarded`.
_RECHECK_FAILED_HOSTED = ("The re-check stopped before it finished. Try again later, and if it "
                          "keeps happening, ask whoever runs this server.")


def _recheck_error(error) -> str | None:
    """What the status poll says of a sweep's error: on a hosted board a
    sentence, the text itself in the log; otherwise the text, as it always was."""
    if not error or not _remote_owner():
        return error or None
    print(f"[ui] Re-check failed: {error}")
    return _RECHECK_FAILED_HOSTED


def _run_recheck() -> None:
    """Worker: run the core sweep against the active tracker, folding live
    progress and the final summary into _recheck_state for the status poll."""
    def _progress(checked, total, discarded):
        with _recheck_state_lock:
            _recheck_state.update(checked=checked, total=total, discarded=discarded)
    try:
        # drain() loops budgeted sweeps until the backlog is covered (it
        # self-limits to a single sweep when there are <= budget roles), so a
        # backlog larger than one budget is fully gone through from the UI
        # instead of stopping at one budget with hundreds deferred. Each row is
        # read as the board shows it (effective_statuses), so a status set
        # here and not yet in the tracker is never Discarded over.
        summary = recheck.drain(_career_ops(), progress=_progress,
                                overlay=state_sync.effective_statuses)
        error = _recheck_error(summary.get("error"))
        with _recheck_state_lock:
            # A drain that hit an error mid-way still returns the completed
            # cycles' partial counts (already written to disk) — surface those
            # AND ok=False, rather than a zeroed failure.
            _recheck_state.update(
                running=False, done=True, ok=not summary.get("error"),
                error=error,
                checked=summary["checked"], discarded=summary["discarded"],
                unconfirmed=summary.get("unconfirmed", 0),
                throttled=summary.get("throttled", 0),
                deferred=summary.get("deferred", 0),
                unverifiable=summary.get("unverifiable", 0),
                indeed_unchecked=summary.get("indeed_unchecked", 0), dead=summary["dead"])
    except Exception as e:  # surface failure to the UI rather than hang on running
        error = _recheck_error(str(e) or type(e).__name__)
        with _recheck_state_lock:
            _recheck_state.update(running=False, done=True, ok=False, error=error)


@app.post("/api/recheck-liveness")
def recheck_liveness(request: Request) -> JSONResponse:
    """Start a background liveness sweep of the Evaluated tracker roles. 409 if
    one is already running, a local pipeline run is in progress, or a Refresh
    or Push holds the tracker; 503 with features' sentence when this server
    cannot check postings at all. Poll /api/recheck-liveness/status for
    progress + the dead list. It spends no AI, so it takes no work slot, and
    an Add-Job may run beside it: the sweep's Discards are written under the
    merge lock, re-read first (recheck._still_dead)."""
    _refuse_during_local_run()
    blocker = features.first_blocker(
        features.recheck_gaps(hosted=_caller_kind(request) == "owner"))
    if blocker:
        raise HTTPException(status_code=503, detail=blocker.message)
    # _recheck_lock is held by a sync for its whole run, so a sweep never
    # starts beside one — refused at once rather than waited for: a Refresh
    # holds it for minutes, and a request held that long behind a proxy is a
    # gateway timeout while the sweep then starts anyway. Otherwise it is held
    # only for the instant a sweep marks itself running, below.
    if not _recheck_lock.acquire(blocking=False):
        raise HTTPException(status_code=409,
                            detail=_BOARD_SYNCING if _sync_in_flight else _RECHECK_RUNNING)
    try:
        with _recheck_state_lock:
            if _recheck_state.get("running"):
                raise HTTPException(status_code=409, detail=_RECHECK_RUNNING)
            _recheck_state.clear()
            _recheck_state.update(_recheck_idle())
            _recheck_state.update(running=True, started_at=time.time())
            snapshot = dict(_recheck_state)
    finally:
        _recheck_lock.release()
    threading.Thread(target=_run_recheck, daemon=True).start()
    return JSONResponse(snapshot)


@app.get("/api/recheck-liveness/status")
def recheck_liveness_status() -> JSONResponse:
    with _recheck_state_lock:
        return JSONResponse(dict(_recheck_state) if _recheck_state else _recheck_idle())


# ── career-ops skills ──────────────────────────────────────────────────────

class SkillRequest(BaseModel):
    skill: str
    num: str
    path: str  # "api" | "cli"


def _find_role(num: str) -> dict | None:
    for row in data.load_jobs(_career_ops())["rows"]:
        if str(row.get("num")) == str(num):
            return row
    return None


def _skill_role(num: str, skill: str) -> tuple[str, str, Path | None]:
    """(company, title, report file) of triaged role `num` for a skill, or a
    404; for the Apply assistant, a 409 where only the person may apply
    (handoff.by_hand). The report resolves to an absolute path from the *active* data dir —
    it may live in a Refresh artifact cache, not under career-ops/reports/."""
    role = _find_role(num)
    if role is None:
        raise HTTPException(status_code=404, detail=f"No triaged role #{num}.")
    report_file = data.find_report_file(_career_ops() / "reports", role.get("report_num", ""))
    if skill == "apply":
        url = data.extract_url(role.get("notes", "")) or (
            report_header_url(report_file.read_text(encoding="utf-8")) if report_file else "")
        if why := handoff.by_hand(url):
            raise HTTPException(status_code=409, detail=why)
    return role.get("company") or "company", role.get("role") or "role", report_file


def _cli_skill_command(skill: str, company: str, title: str, report_file: Path | None) -> str:
    """The hand-off command both CLI routes return, built server-side. Every CLI
    skill runs under career-ops' skill router, which tells the agent to read
    profile.yml whole, so the file is scrubbed first (#227; see
    _batch_common.scrub_profile_yml_file). The local checkout rides along so a
    tailoring skill can name the candidate's tailoring preferences file."""
    career_ops = _career_ops_local()
    scrub_profile_yml_files(career_ops)
    return skills.skill_command(skill, report_file, company, title, career_ops)


# Each page control (an element id in static/index.html) and the request it
# exists to make. /api/capabilities hides a control whose request THIS caller
# cannot make, judged by the guard's own predicate (_caller_may), so the list of
# what is hidden is derived from the gate and never kept by hand beside it.
# skill-actions also holds the per-role hand-off prompt, whose text names paths
# on this server's disk, so it goes with the skills for every non-local caller
# — and so does its route (_LOCAL_ONLY_READS), since hiding a button is not
# refusing the request behind it.
_CONTROL_ROUTES = {
    "add-job-btn": ("POST", "/api/jobs/add-async"),
    "run-btn": ("POST", "/api/run"),
    "run-local-btn": ("POST", "/api/run-local"),
    "handoff-btn": ("POST", "/api/handoff/build"),
    "recheck-btn": ("POST", "/api/recheck-liveness"),
    "setup-link": ("POST", "/api/onboard"),
    "update-btn": ("POST", "/api/template/update"),
    "push-btn": ("POST", "/api/push-status"),
    "refresh-btn": ("POST", "/api/refresh"),
    "skill-actions": ("POST", "/api/skills/run"),
    # The apply kit's and interview prep's buttons sit in the report pane
    # outside skill-actions, which every non-local caller loses: both are the
    # owner's too.
    "kit-btn": ("POST", "/api/kit/build"),
    "prep-btn": ("POST", "/api/skills/start"),
    # So are an application's, the switch in the toolbar that stops them all, and
    # the one that has them go by themselves.
    "application-btn": ("POST", "/api/application/start"),
    "stop-btn": ("POST", "/api/application/stop"),
    "auto-btn": ("POST", "/api/auto"),
    "answers-btn": ("POST", "/api/usual-answers"),
    "ready-bar": ("POST", "/api/ready"),
}


# The settings a remote owner may not change through a route they may reach
# (POST /api/onboard/local-config): each LocalConfigRequest field, the id of
# the wizard control that sets it (static/onboard.html, held by a test), and
# what it is in a sentence. Each says where this server, not the person, runs
# or writes something — the agent CLI it would launch, a folder on its disk,
# what that agent does at Submit — so it is the admin's; save_local_config
# refuses a non-empty one with 400, and `mode.refused_fields` hands the page
# the controls to hide. Ollama and an agent CLI's own sign-in are refused the
# same way (_THIS_MACHINE_PROVIDERS): they run on this server's own machine,
# at an address only .env could name, or on a person's plan signed in there.
_OWNER_REFUSED_FIELDS = {
    "batch_cli": ("local-cli-select", "the agent CLI"),
    "handoff_out_dir": ("local-handoff-dir", "the browser-agent handoff folder"),
    "handoff_submit_policy": ("local-submit-policy", "what the agent does at Submit"),
}
_THIS_MACHINE_PROVIDERS = frozenset({"ollama", *agent_cli.HEADLESS_PROVIDERS})


def _mode(request) -> dict:
    """Who is asking (`_caller_kind`), the controls they cannot use, and —
    for the owner — the settings fields they cannot set, each with its
    control's id on the wizard page."""
    kind = _caller_kind(request)
    return {"kind": kind,
            "hide": [cid for cid, (method, path) in _CONTROL_ROUTES.items()
                     if not _caller_may(request, method, path)],
            "refused_fields": ({f: cid for f, (cid, _) in _OWNER_REFUSED_FIELDS.items()}
                               if kind == "owner" else {})}


@app.get("/api/capabilities")
def capabilities(request: Request) -> JSONResponse:
    """Report which skill execution paths are available (agent CLI / API key),
    the user's preferred default, and the skill catalog, so the UI can render
    actions and route or prompt per skill; as `mode`, who is asking and which
    page controls they cannot use; and, as `features`, what this server is
    ready to do (pipeline/app/features.py)."""
    # The status vocabulary rides along: the SPA keeps its own STATES list for
    # first paint, and career-ops adding a 10th state must not require editing
    # it. Board columns and the report pane's picker use this when it arrives.
    # The score lines ride along for the same reason: the pill colours follow the
    # evaluator's bands (#208), so moving a band must not need a JS edit.
    mode = _mode(request)
    return JSONResponse({
        **skills.capabilities(),
        "states": data.canonical_states(),
        "score_lines": {"apply": APPLY_MIN_SCORE, "skip": SKIP_BELOW},
        # What this caller may reach BY DESIGN. Computed per request, since the
        # same process answers the owner, a LAN viewer and the admin. Readiness
        # (a prerequisite missing on this server) is a different question with a
        # different remedy, so it gets its own key, "features", beside this
        # one, never folded into `hide`.
        "mode": mode,
        # What this server can do right now, per feature, and who can fix what
        # it cannot — the same answer Add-Job's pre-flight refuses with. A
        # remote owner gets the hosted view: their profile and AI key are theirs
        # to add in ⚙ Setup, every other gap is the admin's, and the merge must
        # be able to run.
        "features": features.report(_career_ops_local(), hosted=mode["kind"] == "owner",
                                    root=ROOT),
        "applications_stopped": applications.stopped(),
        "auto": _auto_is_on(),
        "packets": packets.has_run(_career_ops_local()),
    })


@app.post("/api/skills/run")
def run_skill(req: SkillRequest) -> JSONResponse:
    """Run a career-ops skill for a triaged role.

    `path="cli"` returns a ready-to-run command for the user's agent (we don't
    spawn it) — works for every skill. `path="api"` runs a bounded synchronous
    provider call and is only valid for skills that declare `api=True`
    (currently résumé-markdown); CLI-only skills reject it with guidance."""
    spec = skills.SKILLS.get(req.skill)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Unknown skill {req.skill!r}.")
    company, title, report_file = _skill_role(req.num, req.skill)

    if req.path == "cli":
        if not skills.cli_available():
            raise HTTPException(
                status_code=400,
                detail=f"No agent CLI found (looked for '{skills.cli_name()}'). "
                       "Install one or set BATCH_CLI"
                       + ("." if not spec["api"] else ", or use the API path."),
            )
        return JSONResponse({
            "ok": True, "path": "cli",
            "command": _cli_skill_command(req.skill, company, title, report_file),
            "cwd": "career-ops",
            # Through skill_prereqs, not spec["prereqs"]: the Playwright-MCP
            # note is expanded for the CLI resolved on THIS request.
            "prereqs": skills.skill_prereqs(req.skill),
        })

    if req.path == "api":
        if not spec["api"]:
            raise HTTPException(
                status_code=400,
                detail=f"'{spec['label']}' is CLI-only (it needs agent tools the "
                       "API path can't provide). Use the CLI path.",
            )
        provider = skills.detect_provider()
        if provider is None:
            # detect_provider also says None for a key whose SDK is missing,
            # and telling that person to set a key they have sends them the
            # wrong way: features words the SDK case, as Add-Job's refusal does.
            sdk = [g for g in features.provider_gaps(hosted=False)
                   if g.code == features.PROVIDER_SDK]
            raise HTTPException(
                status_code=400,
                detail=(f"{sdk[0].message.rstrip('.')}, or use the CLI path." if sdk else
                        "No LLM API key configured. Set one (e.g. GEMINI_API_KEY) "
                        "or use the CLI path."),
            )
        # The report (resolved above) is the JD signal.
        role_context = report_file.read_text(encoding="utf-8") if report_file else \
            f"# {company} — {title}\n(No evaluation report on disk; tailor from the CV only.)"
        try:
            out = skills.tailor_resume_markdown(
                _career_ops_local(), role_context, company,
                provider, os.environ.get("BATCH_MODEL") or None,
            )
        except skills.SkillError as e:
            raise HTTPException(status_code=409, detail=str(e))
        except Exception as e:  # provider/SDK failure
            raise HTTPException(status_code=502, detail=f"Provider call failed: {e}")
        return JSONResponse({
            "ok": True, "path": "api", "provider": provider,
            "output_file": out.name,
            "download_url": f"/api/skills/output/{out.name}",
        })

    raise HTTPException(status_code=400, detail="path must be 'api' or 'cli'.")


class SkillLaunchRequest(BaseModel):
    skill: str
    num: str


@app.post("/api/skills/launch")
def launch_skill(req: SkillLaunchRequest) -> JSONResponse:
    """Open a new terminal window and run the skill's CLI hand-off command —
    one-click alternative to copy/paste. The command is rebuilt server-side
    (same logic as the CLI path of /api/skills/run), so the client can't smuggle
    arbitrary commands; the new window is visible and the user can kill it."""
    if not skills.terminal_available():
        raise HTTPException(
            status_code=501,
            detail="Run-in-terminal isn't wired up on this OS yet. Use Copy command.",
        )
    if req.skill not in skills.SKILLS:
        raise HTTPException(status_code=404, detail=f"Unknown skill {req.skill!r}.")
    if not skills.cli_available():
        raise HTTPException(
            status_code=400,
            detail=f"No agent CLI found (looked for '{skills.cli_name()}'). "
                   "Install one or set BATCH_CLI.",
        )
    command = _cli_skill_command(req.skill, *_skill_role(req.num, req.skill))
    # Launch from the repo root so the `cd career-ops` at the start of the
    # command resolves consistently regardless of where the UI was launched.
    try:
        info = skills.launch_in_terminal(command, str(ROOT))
    except skills.SkillError as e:
        raise HTTPException(status_code=501, detail=str(e))
    except OSError as e:  # rare: temp-file or Popen problem
        raise HTTPException(status_code=502, detail=f"Couldn't open a terminal: {e}")
    return JSONResponse({
        "ok": True, "launched": True, "command": command, **info,
    })


# What a skill's output may be downloaded as, by suffix: a type of its own each,
# rather than mimetypes' platform tables (the reason .js and .css are pinned).
_SKILL_OUTPUT_TYPES = {
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


@app.get("/api/skills/output/{filename}")
def skill_output(filename: str) -> FileResponse:
    """Download a generated skill artifact from the local career-ops output/:
    a file directly in it, by a name that is exactly a file name (no path in
    it, not a dotfile — the LibreOffice profile, the fit's scratch and the
    markers are dot-named), with a suffix it may be sent as, as an
    attachment. A local-only read (_LOCAL_ONLY_READS): it is a person's
    résumé, and the skills that write it are the machine's."""
    suffix = Path(filename).suffix.lower()
    if (Path(filename).name != filename or filename.startswith(".")
            or suffix not in _SKILL_OUTPUT_TYPES):
        raise HTTPException(status_code=404, detail="Output file not found.")
    f = _career_ops_local() / "output" / filename
    if not f.is_file():
        raise HTTPException(status_code=404, detail="Output file not found.")
    return FileResponse(str(f), filename=filename, media_type=_SKILL_OUTPUT_TYPES[suffix],
                        headers={"Cache-Control": "no-store"})


# ── Onboarding (Phase 3) ───────────────────────────────────────────────────

@app.get("/onboard", response_class=HTMLResponse)
def onboard_page() -> FileResponse:
    """Serve the onboarding wizard SPA."""
    page = STATIC_DIR / "onboard.html"
    if not page.exists():
        raise HTTPException(status_code=404, detail="onboard.html not found")
    return FileResponse(str(page), headers={"Cache-Control": "no-cache"})


# What a hosted owner is told when the board cannot reach their copy at all
# and gh's answer is not a token problem (gh.access_problem says those).
_OWNER_GITHUB_UNREACHABLE = ("This board can't reach your GitHub copy right now — try again, "
                             "and if it keeps happening, ask whoever runs this server.")
# And when there is no gh to run (features.github_gap says the same before).
_OWNER_NO_GH = ("This board can't reach GitHub yet (its GitHub CLI isn't installed). "
                "Ask whoever runs this server.")


def _gh_problem(exc: Exception, owner: bool, *,
                about: str | None = "secrets and variables") -> str:
    """What a gh failure is said as: a token problem in its own words
    (gh.access_problem, `about` the secrets or variables the call was on),
    else gh's text for a local user, who can act on it — the install advice
    when there is no gh (GhNotFound) — and one sentence for a hosted owner,
    who cannot. A permission refused on anything but the secrets and
    variables (`about=None`) is not the permission access_problem names, so
    it is not said as one."""
    if isinstance(exc, gh.GhNotFound):
        return _OWNER_NO_GH if owner else str(exc)
    problem = (gh.access_problem(exc, hosted=owner, about=about)
               if about or not gh.denied(exc) else None)
    return problem or (_OWNER_GITHUB_UNREACHABLE if owner else str(exc))


# What a hosted owner is told when GitHub would not start a run, or list the
# runs ▶ Run now checks first, and the cause is not the token's
# (gh.access_problem says those).
_OWNER_RUN_FAILED = ("Couldn't start a run on GitHub — try again in a few minutes, and if it "
                     "keeps happening, ask whoever runs this server.")
_OWNER_RUN_STATUS_FAILED = ("Couldn't check your runs on GitHub — try again in a few minutes, "
                            "and if it keeps happening, ask whoever runs this server.")


def _run_problem(exc, fallback: str) -> str:
    """A hosted owner's sentence for a gh failure on the copy's workflow runs:
    no gh, a token problem — runs need the token's Actions permission, not
    the Secrets and Variables the wizard's calls do — or else `fallback`."""
    if isinstance(exc, gh.GhNotFound):
        return _OWNER_NO_GH
    if isinstance(exc, gh.GhError):
        problem = gh.access_problem(exc, hosted=True, about="workflow runs",
                                    permission="Actions")
        if problem:
            return problem
    return fallback


@app.get("/api/onboard/status")
def onboard_status(request: Request) -> JSONResponse:
    """Report the target repo, its visibility, and which required secrets are
    already set — so the UI can show 'needs setup' vs 'already configured'.

    Three reads, each in its own try, because a token can be allowed one and
    not the next (a board token from before the wizard opened to its owner
    has no Secrets or Variables permission): the repo and its visibility,
    without which there is no answer (502); the secret names, whose failure
    is `secrets_readable: false` with the readiness fields null; and the
    variables (`variables_readable`). `token_problem` is the sentence for the
    first that failed, so the page can say it and still use what was read."""
    owner = _caller_kind(request) == "owner"
    try:
        repo = gh.current_repo()
        visibility = gh.repo_visibility()
    except gh.GhError as e:
        raise HTTPException(status_code=502, detail=_gh_problem(e, owner, about=None))
    token_problem = None
    try:
        present: set | None = set(gh.list_secret_names())
    except gh.GhError as e:
        print(f"[onboard] could not list repository secrets: {e}")
        present, token_problem = None, _gh_problem(e, owner, about="secrets")
    # Repository VARIABLES are readable (unlike secrets), so edit mode can
    # prefill the digest thresholds, the free-tier flag and the weekly-update
    # box with what the cloud actually runs on. Optional: a copy whose gh can
    # list secrets but not variables still gets a status, with none.
    try:
        variables, variables_readable = gh.list_variables(), True
    except gh.GhError as e:
        print(f"[onboard] could not list repository variables (ignored): {e}")
        variables, variables_readable = {}, False
        token_problem = token_problem or _gh_problem(e, owner, about="variables")
    readable = present is not None
    names = present or set()
    has_provider = any(v in names for v in onboard.PROVIDER_SECRETS.values())
    required_present = [s for s in onboard.REQUIRED_SECRETS if s in names]
    return JSONResponse({
        "repo": repo,
        "visibility": visibility,
        "secrets_readable": readable,
        "variables_readable": variables_readable,
        "token_problem": token_problem,
        "secrets_present": sorted(names),
        # The digest's delivery channels, by the secrets the sender reads:
        # Discord needs the webhook; email needs an address AND a host (the
        # port, user and password have defaults or are optional).
        "has_digest_discord": onboard.DIGEST_DISCORD_SECRET in names if readable else None,
        "has_digest_email": (all(n in names for n in onboard.DIGEST_EMAIL_REQUIRED)
                             if readable else None),
        "variables": variables,
        # Whether an LLM key is already on the repo, which is what makes the
        # wizard's API-key field optional. Edit mode used to imply it — you only
        # got there by having submitted a key — but edit mode is now entered by
        # any configured copy, including one set up from the CLI that has never
        # written a secret. Reported rather than inferred (#145). Null when the
        # secrets could not be read: unknown, not "no".
        "has_provider": has_provider if readable else None,
        "ready": (len(required_present) == len(onboard.REQUIRED_SECRETS) and has_provider
                  if readable else None),
        # What a Save from here would replace in the copy's cloud setup with
        # what the wizard generates from the form alone (the Save refuses it
        # until told to, onboard.cloud_setup_at_risk), said before the person
        # fills eight steps. The résumé counts as absent until one is on file,
        # though an upload in the Save would supply it.
        "cloud_setup_not_here": (onboard.cloud_setup_at_risk(ROOT, names) if readable else []),
    })


@app.get("/api/onboard/load-config")
def onboard_load_config() -> JSONResponse:
    """What the wizard should prefill, and the state that gates it.

    Three independent questions, answered separately because they have
    independent answers (#145):

    `form` — what to show in the fields. The last-submitted sidecar (minus
    api_key) MERGED UNDER what config/search.yml and career-ops/config/profile.yml
    currently say, so a copy configured by `setup-profile.mjs` or by hand
    prefills too, and a hand edit made since the last submit is what you see
    before the wizard offers to overwrite it. Null when neither source has
    anything. See onboard.prefill_form for which source wins where.

    `configured` — has this copy been set up at all, by any route? Gates edit
    mode. This used to be "is there a sidecar", i.e. "did someone submit THIS
    WIZARD before" — false forever for every other setup route, which left those
    copies with no prefill and a resume gate nothing could satisfy.

    `has_resume` — is a resume already on disk? Gates step 0's upload
    requirement, and resolves it the way the submit path and the filter stage do
    (RESUME_PATH, else the resumes/resume.* probe, else the resume.txt sidecar).
    Matching the fixed filenames alone made a RESUME_PATH resume read as absent
    here while the filter was scoring against it.

    `has_state` answers a fourth question: is there job-search RESULT data to
    wipe? It gates the Danger zone, which must not face a first-time user (there
    is nothing to reset) but must reach anyone who has results (they are the
    only people who want it). None of the above answers it — a copy set up from
    the CLI has no sidecar, a hand-dropped resume predates any run, and
    `run-ui.sh --data` can point at a full tracker with no local resume at all.
    So ask the data."""
    co = _career_ops()
    has_state = any((
        (co / "data" / "applications.md").exists(),
        (co / "data" / "scan-history.tsv").exists(),
        any((co / "reports").glob("*.md")) if (co / "reports").is_dir() else False,
    ))
    configured = onboard.is_configured(ROOT, co)
    return JSONResponse({
        # Prefill only a copy that IS configured. config/search.yml exists from
        # the moment setup runs — it is a copy of search.example.yml — so
        # deriving from it unconditionally showed a FIRST-TIME user the demo's
        # Toronto passes, its "senior, manager" roles-to-avoid and its easy-apply
        # pass as though they were their own answers, with no edit-mode banner to
        # say otherwise; submitting without noticing wrote a search they never
        # asked for. `is_configured` already refuses to read search.yml as
        # evidence for exactly this reason, and prefill has to refuse it too.
        "form": (onboard.prefill_form(ROOT, co) or None) if configured else None,
        "configured": configured,
        "has_resume": onboard.resume_on_file(ROOT),
        "has_state": has_state,
        # Per-pass settings this wizard cannot express, which a Save would drop —
        # only reachable now that hand-written configs get this far. Empty for
        # anything the wizard itself wrote.
        "search_detail_at_risk": (
            onboard.search_detail_at_risk(ROOT / "config" / "search.yml") if configured else []
        ),
        # The largest file the wizard's two uploads take, so the page can say
        # so before sending one (a proxy's own refusal of a larger body is an
        # HTML page, never this sentence).
        "upload_max_bytes": {"resume": onboard.RESUME_UPLOAD_MAX_BYTES,
                             "guidance": onboard.GUIDANCE_IMPORT_MAX_BYTES},
    })


def _too_big(limit: int, what: str) -> HTTPException:
    return HTTPException(status_code=413,
                         detail=f"That file is over {limit // (1024 * 1024)} MB — {what}.")


async def _read_capped_body(request: Request, limit: int, too_big: HTTPException) -> bytes:
    """The request's body, refused with `too_big` as soon as it passes `limit`
    bytes — by its declared length before a byte is read, else as it arrives —
    so an oversized upload is never held whole. The body is the file itself,
    not a multipart form: a form part is spooled to disk whole before the
    route runs, where a raw body can be refused at the cap."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise too_big
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise too_big
    return bytes(body)


@app.post("/api/onboard/parse-resume")
async def onboard_parse_resume(request: Request, filename: str = "") -> JSONResponse:
    """Extract contact details from an uploaded resume (Markdown / PDF / DOCX / ODT) to
    autofill the onboarding 'About' step. Pure local parse — no gh calls,
    nothing written. The body is the file itself and `filename` names its
    format, as for extract-text, capped at onboard.RESUME_UPLOAD_MAX_BYTES."""
    from pipeline.resume_text import IMPORT_SUFFIXES

    suffix = Path(filename).suffix.lower()
    if suffix not in IMPORT_SUFFIXES:       # before a byte of the body is read
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file format {suffix or '(none)'!r}. "
                   f"Use one of: {', '.join(IMPORT_SUFFIXES)}.")
    data = await _read_capped_body(
        request, onboard.RESUME_UPLOAD_MAX_BYTES,
        _too_big(onboard.RESUME_UPLOAD_MAX_BYTES, "upload a smaller résumé"))
    if not data:
        raise HTTPException(status_code=400, detail="resume file is empty")
    # Off the event loop: a long PDF is seconds of pdfplumber, and the UI is one
    # worker, so every other request would wait for it.
    text = await run_in_threadpool(_extract_or_400, onboard.extract_resume_text, data,
                                   filename, what="that résumé")
    return JSONResponse(onboard.parse_resume_info(text))


def _extract_or_400(extract, *args, what: str):
    """`extract(*args)`, its failures as the 400 the wizard shows. A ValueError
    (an unsupported format, text that is not UTF-8) already says what to do;
    anything else is one of the per-format libraries' own errors, which can
    name the temp file the upload was opened from on this server's disk, and
    say nothing a person can act on: it goes to the log, and they are told
    the likely causes (`what` is "that résumé" or the file's own name)."""
    try:
        return extract(*args)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        print(f"[onboard] could not read {what}: {type(e).__name__}: {e}")
        raise HTTPException(
            status_code=400,
            detail=(f"Couldn't read {what} — it may be damaged or password-protected. Save it "
                    "again as a PDF or DOCX and try that.")) from None


def _no_text_found(what: str) -> HTTPException:
    return HTTPException(status_code=400,
                         detail=f"No text found in {what} (is it a scanned image or empty?).")


@app.post("/api/onboard/extract-text")
async def onboard_extract_text(request: Request, filename: str = "") -> JSONResponse:
    """The text of a document (Markdown, .txt, DOCX, ODT, PDF), capped, for the
    wizard's tailoring-guidance "Import from file": the client FILLS the
    textarea with it, so the person reviews and edits exactly what becomes
    trusted prompt text before Save. Nothing is stored here — the text goes
    back in the response, and the one temp file a PDF/DOCX/ODT extraction needs
    is removed before it returns.

    The body is the file itself and `filename` names its format, rather than a
    multipart form (_read_capped_body says why). Like every onboard route it is
    behind the cross-origin guard, and refused for a LAN peer by default
    (`_LAN_MUTABLE` does not name it); a hosted board's owner may use it."""
    from pipeline.resume_text import SUPPORTED_SUFFIXES

    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:     # before a byte of the body is read
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file format {suffix or '(none)'!r}. "
                   f"Use one of: {', '.join(SUPPORTED_SUFFIXES)}.")
    body = await _read_capped_body(
        request, onboard.GUIDANCE_IMPORT_MAX_BYTES,
        _too_big(onboard.GUIDANCE_IMPORT_MAX_BYTES,
                 "import a smaller document, or paste the guidance in"))
    if not body:
        raise HTTPException(status_code=400, detail="That file is empty.")
    # Off the event loop: a long PDF is seconds of pdfplumber, and the UI is one
    # worker, so every other request would wait for it.
    result = await run_in_threadpool(_extract_or_400, onboard.import_guidance_text,
                                     body, filename, what=filename)
    if not result["text"]:
        raise _no_text_found("that file")
    return JSONResponse(result)


# The registry owns the vocabulary (and its default); this is a view of it, so
# the save endpoint can't accept a CLI a run wouldn't resolve.
_KNOWN_CLIS = list(agent_cli.AGENT_CLIS)
_KNOWN_PROVIDERS = set(PROVIDER_DEFAULTS)


@app.get("/api/onboard/providers")
def get_providers(request: Request) -> JSONResponse:
    """Return detected local LLM providers (API keys present in env) and
    installed CLI tools so the setup wizard can show what's available for
    local Add Job evaluations.

    A remote owner gets only what is about them: which providers the board has
    a key for (booleans, never a value, and which of those keys is the one
    whoever runs the server set, `admin_key`), the models and the free-tier
    numbers. Nothing about the server itself — its agent CLIs, its paths, the
    submit policies its agent follows, a local Ollama — which the owner can
    neither use nor change (_OWNER_REFUSED_FIELDS); those keys are absent."""
    owner = _caller_kind(request) == "owner"
    api_providers = []
    for name, key_var in onboard.PROVIDER_SECRETS.items():
        entry = {
            "name": name,
            "configured": bool(os.environ.get(key_var, "").strip()),
            "key_var": key_var,
            "default_model": PROVIDER_DEFAULTS.get(name, ""),
        }
        if owner:
            # Whether the board's key is the one its deployment set, which a
            # key typed here does not replace on the board (save_local_config).
            entry["admin_key"] = key_var in _ENV_BEFORE_DOTENV
        api_providers.append(entry)
    current = {
        "batch_provider": os.environ.get("BATCH_PROVIDER", ""),
        "batch_model": os.environ.get("BATCH_MODEL", ""),
        "gemini_free_tier": gemini_limits.conforming_enabled(),
        # The effective limits (baked table + this user's overrides), so the
        # wizard's hint quotes real numbers instead of a fourth hand-copy of
        # them, and can prefill the fields for the model already configured.
        "gemini_limits": gemini_limits.effective_limits(),
        "gemini_limits_user": gemini_limits.user_limits(),
        # Tailoring model/provider (blank = inherit the eval model/provider).
        "tailor_provider": os.environ.get("TAILOR_PROVIDER", ""),
        "tailor_model": os.environ.get("TAILOR_MODEL", ""),
    }
    payload = {
        "api_providers": api_providers,
        # What a blank BATCH_MODEL resolves to on Gemini's free tier — computed
        # from the limits table (never a baked string), the same call
        # onboard_submit writes to the cloud when the model is left blank.
        "free_tier_recommendation": gemini_limits.batch_recommendation() or "",
        "current": current,
        "provider_defaults": {k: v for k, v in PROVIDER_DEFAULTS.items()
                              if not (owner and k in _THIS_MACHINE_PROVIDERS)},
    }
    if owner:
        return JSONResponse(payload)
    api_providers.append({
        "name": "ollama",
        "configured": bool(os.environ.get("OLLAMA_BASE_URL", "").strip()),
        "key_var": "OLLAMA_BASE_URL",
        "default_model": PROVIDER_DEFAULTS.get("ollama", "qwen2.5:32b"),
    })
    for name, cli in agent_cli.HEADLESS_PROVIDERS.items():
        # No key: what it can lack is the CLI. Whether it is signed in is asked
        # when it is used, since that starts a process.
        api_providers.append({
            "name": name,
            "configured": agent_cli.cli_available(cli),
            "key_var": "",
            "default_model": PROVIDER_DEFAULTS.get(name, ""),
            "missing": "not installed",
            "note": cli.headless.pays,
        })
    current.update({
        "batch_cli": agent_cli.resolve_cli().id,
        "handoff_submit_policy": handoff.submit_policy(),
        "gemini_limits_path": str(gemini_limits.override_path()),
        "handoff_out_dir": os.environ.get("HANDOFF_OUT_DIR", ""),
    })
    # The registry's view of every agent CLI. `name`/`available` are the
    # fields onboard.js read first; the rest let the wizard render the tier
    # (free/paid), the tier note verbatim, the install line, which one is the
    # default and the "apply only" note on a CLI --batch can't run, without a
    # second copy of any of it in the markup.
    payload["cli_tools"] = [
        {
            "name": c.id, "available": agent_cli.cli_available(c),
            "id": c.id, "label": c.label, "tier": c.tier, "tier_note": c.tier_note,
            "install_hint": c.install_hint, "installed": agent_cli.cli_available(c),
            "default": c.id == agent_cli.DEFAULT_CLI,
            "batch_note": "" if c.batch else agent_cli.APPLY_ONLY_LABEL,
        }
        for c in agent_cli.AGENT_CLIS.values()
    ]
    # The submit policies in display order with their glosses, so the
    # wizard's select restates handoff.SUBMIT_POLICIES rather than a copy.
    payload["submit_policies"] = [
        {"id": pid, "gloss": gloss, "default": pid == handoff.DEFAULT_SUBMIT_POLICY}
        for pid, gloss in handoff.SUBMIT_POLICIES.items()
    ]
    return JSONResponse(payload)


class LocalConfigRequest(BaseModel):
    batch_provider: str = ""
    batch_model: str = ""
    batch_cli: str = ""
    api_key: str = ""   # optional — write the provider's API key to .env too
    # Sent by the wizard's Provider step, which names the CLOUD's provider: an
    # evaluation provider that only runs on this machine stays chosen.
    keep_this_machine: bool = False
    # Conform eval/tailoring to Gemini free-tier limits. None (absent) leaves
    # GEMINI_FREE_TIER as it is: the checkbox lives on the wizard's Provider
    # step now, and the Local step's Save — which never mentions it — must not
    # unset what that step wrote.
    gemini_free_tier: bool | None = None
    # The user's own AI Studio numbers: {model_id: {rpm, tpm, rpd}}, or a model
    # mapped to null to clear it. None (absent) leaves the file untouched — an
    # omitted field must not wipe limits saved by an earlier visit to the wizard.
    gemini_limits: dict | None = None
    # Resume tailoring can use a different (usually stronger) model — and even a
    # different provider — than bulk evaluation. Blank tailor_* = inherit the eval
    # model/provider. tailor_api_key (optional) is the tailor provider's key.
    #
    # None (absent) leaves the key alone, the same rule as gemini_free_tier above
    # and for the same reason: TWO screens post here. The Provider step posts on
    # the way past with only its own fields, and a blank string means "unset", so
    # a `str = ""` default made walking forward through the wizard wipe a
    # cross-provider tailoring model and a handoff folder the user had set on the
    # Local step. Only the screen that SHOWS a field may clear it, and it clears
    # it by sending "".
    tailor_provider: str | None = None
    tailor_model: str | None = None
    tailor_api_key: str = ""
    # Where the browser-agent work-orders land (blank = output/handoff default).
    # Point it at a folder your agent can reach; setting it creates + seeds the dir.
    handoff_out_dir: str | None = None
    # What the browser agent does at the Submit button: a handoff.SUBMIT_POLICIES
    # id (aliases accepted, the canonical id is written); blank unsets the key,
    # which is the default policy. None (absent) leaves it alone, the same rule
    # as the fields above and for the same reason — the Local step is the only
    # screen that shows this select, so no other post may clear it, and the
    # Provider step used to carry it through from a select that is still empty
    # until /api/onboard/providers lands.
    handoff_submit_policy: str | None = None


_ENV_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _validate_provider(name: str, label: str) -> str:
    """Lowercase + validate a provider name against the known set (400 on a typo);
    returns the normalized name, empty when unset. Shared by the eval and tailoring
    provider fields so the check lives in one place."""
    norm = name.strip().lower()
    if norm and norm not in _KNOWN_PROVIDERS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown {label} {norm!r}. Valid: {', '.join(sorted(_KNOWN_PROVIDERS))}",
        )
    return norm


# Provider names as a person reads them, for the sentences below; any other is
# its id capitalised.
_PROVIDER_LABELS = {"openai": "OpenAI", "deepinfra": "DeepInfra",
                    "openrouter": "OpenRouter", "deepseek": "DeepSeek",
                    **{name: cli.label for name, cli in agent_cli.HEADLESS_PROVIDERS.items()}}
# What each setting the owner may set is, for the sentence naming the ones the
# deployment's own environment already sets (save_local_config's `kept`).
_SETTING_WORDS = {
    "BATCH_PROVIDER": "AI provider", "BATCH_MODEL": "model",
    "GEMINI_FREE_TIER": "free-tier setting",
    "TAILOR_PROVIDER": "tailoring provider", "TAILOR_MODEL": "tailoring model",
}


def _provider_label(provider: str) -> str:
    return _PROVIDER_LABELS.get(provider, provider.capitalize())


def _owner_config_refusal(req: LocalConfigRequest, provider: str,
                          tailor_provider: str | None) -> str | None:
    """Why a remote owner's settings are refused, or None. A refused field is
    refused only when it carries something: the Provider step's post sends
    `batch_cli: ""`."""
    asked = [words for field, (_, words) in _OWNER_REFUSED_FIELDS.items()
             if (getattr(req, field) or "").strip()]
    if asked:
        what = (asked[0] if len(asked) == 1
                else f"{', '.join(asked[:-1])} and {asked[-1]}")
        # Upper-case the first letter alone: str.capitalize() lowercases the
        # rest, which turned "the agent CLI" into "the agent cli".
        return (f"{what[:1].upper()}{what[1:]} can't be changed from the hosted board — "
                f"whoever runs this server sets {'it' if len(asked) == 1 else 'them'}. "
                "Nothing was saved.")
    for name in (provider, tailor_provider):
        if name in _THIS_MACHINE_PROVIDERS:
            return (f"{_provider_label(name)} runs on this server's own machine, so it can't "
                    "be chosen from the hosted board. Pick another provider. Nothing was saved.")
    return None


def _kept_sentence(kept: list[str]) -> str:
    """What the owner is told when the deployment's environment already sets a
    name they asked to set: the board keeps that value, and theirs waits in
    .env, taking over only if the server's is ever removed."""
    keys = {v: k for k, v in onboard.PROVIDER_SECRETS.items()}
    out = []
    for name in kept:
        if name in keys:
            label = _provider_label(keys[name])
            out.append(f"This board keeps using the {label} key whoever runs this server "
                       f"set; yours is saved for your copy's daily cloud run when you finish "
                       "Setup.")
    settings = [_SETTING_WORDS.get(n, n) for n in kept if n not in keys]
    if settings:
        out.append(f"This board keeps the {', '.join(settings)} whoever runs this server set.")
    return " ".join(out)


def _skipped_sentence(provider: str) -> str:
    label = _provider_label(provider)
    return (f"This board has no {label} key, so its AI provider wasn't changed. Type your "
            f"{label} key on this step to use {label} on the board too.")


@app.post("/api/onboard/local-config")
def save_local_config(req: LocalConfigRequest, request: Request) -> JSONResponse:
    """Write BATCH_PROVIDER, BATCH_MODEL, BATCH_CLI (and optionally the
    provider API key) to the local .env and update os.environ immediately.

    `keep_this_machine` is the Provider step saying it names the cloud's
    provider: a BATCH_PROVIDER that only runs here (Ollama, an agent CLI's
    sign-in) and its model are left alone, since the cloud can't use them and
    the person chose them for this machine.

    A hosted board's owner may set the keys and model choices and nothing
    else (_OWNER_REFUSED_FIELDS, Ollama), and three more rules hold for
    them. A name the deployment's own environment set (the admin's
    millhand-key) is written to .env but not into this process — the board
    keeps the admin's value, as it would on the next start, and theirs takes
    over only if the admin removes it — and is listed in `kept`. The provider
    choice (BATCH_PROVIDER/BATCH_MODEL, and the tailoring pair) is written only
    when the board will have a key for it after this save, else listed in
    `skipped`: the Provider step posts the cloud's provider on the way past,
    and a working admin-keyed board must not be pointed at one it has no key
    for. And a blank Gemini model is the free tier's recommendation, as the
    cloud's is (onboard_submit), not the provider default's 20 requests a day.
    `warning` says each in a sentence."""
    from dotenv import set_key, unset_key

    # Before any validation, so no message ever repeats the value. set_key with
    # quote_mode="never" writes a value verbatim, so an embedded line break adds
    # a line of the sender's choosing to .env, which load_dotenv honours on the
    # next start (NODE_OPTIONS=--require=…, say). Every string field is checked,
    # not a list of the ones _set writes today, so a field added later cannot be
    # forgotten here; the value checked is the stripped one _set receives, so a
    # trailing newline from a paste is still fine.
    for field, value in req.model_dump().items():
        if isinstance(value, str) and _ENV_CONTROL_CHAR_RE.search(value.strip()):
            raise HTTPException(
                status_code=400,
                detail=(f"{field} contains a line break or another control character, "
                        "which .env cannot hold safely, so nothing was saved. Paste "
                        "it again as one line."),
            )

    owner = _caller_kind(request) == "owner"
    provider = _validate_provider(req.batch_provider, "provider")
    tailor_provider = (None if req.tailor_provider is None
                       else _validate_provider(req.tailor_provider, "tailoring provider"))
    if owner and (why := _owner_config_refusal(req, provider, tailor_provider)):
        raise HTTPException(status_code=400, detail=why)
    cli = req.batch_cli.strip()
    if cli and cli not in _KNOWN_CLIS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown CLI {cli!r}. Valid: {', '.join(_KNOWN_CLIS)}",
        )
    submit_policy = (None if req.handoff_submit_policy is None
                     else req.handoff_submit_policy.strip())
    if submit_policy:
        # canonical_policy accepts the aliases the env reader accepts and hands
        # back the id the env reader would resolve, so what .env carries is
        # always a rendered spelling.
        canonical = handoff.canonical_policy(submit_policy)
        if canonical is None:
            raise HTTPException(
                status_code=400,
                detail=(f"Unknown submit policy {submit_policy!r}. "
                        f"Valid: {', '.join(handoff.SUBMIT_POLICIES)}"),
            )
        submit_policy = canonical

    # A key can only be written under its provider's env var — with the select
    # on "auto-detect" (blank) there is nowhere to put it, and silently
    # returning ok while dropping the key strands the user with "no LLM
    # provider configured" later. Reject loudly instead.
    if req.api_key.strip() and not provider:
        raise HTTPException(
            status_code=400,
            detail="Pick a provider for this API key — auto-detect can't tell "
                   "which provider the key belongs to.",
        )
    if req.tailor_api_key.strip() and not tailor_provider:
        raise HTTPException(
            status_code=400,
            detail="Pick a tailoring provider for this API key — leaving it on "
                   "'inherit' can't tell which provider the key belongs to.",
        )

    # A CLI's own sign-in takes no key. Dropping one silently would leave the
    # person thinking it is what pays.
    for name, key in ((provider, req.api_key), (tailor_provider, req.tailor_api_key)):
        cli_provider = agent_cli.HEADLESS_PROVIDERS.get(name)
        if key.strip() and cli_provider:
            raise HTTPException(
                status_code=400,
                detail=(f"{cli_provider.label} signs in with {cli_provider.headless.pays} and "
                        "takes no API key. Clear the key box. Nothing was saved."),
            )

    env_path = ROOT / ".env"
    if not env_path.exists():
        env_path.write_text("", encoding="utf-8")

    updated: list[str] = []
    kept: list[str] = []
    skipped: list[str] = []

    def _set(key: str, value: str) -> None:
        if value:
            set_key(str(env_path), key, value, quote_mode="never")
        else:
            unset_key(str(env_path), key)
        updated.append(key)
        if owner and key in _ENV_BEFORE_DOTENV:
            kept.append(key)            # the deployment's value stays in effect
        elif value:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)

    def _has_key(name: str) -> bool:
        key = onboard.PROVIDER_SECRETS.get(name)
        return key is None or bool(os.environ.get(key, "").strip())

    # The provider's API key first, so the choice below is judged against a
    # board that has it.
    api_key = req.api_key.strip()
    if api_key and provider and provider in onboard.PROVIDER_SECRETS:
        _set(onboard.PROVIDER_SECRETS[provider], api_key)
    model = req.batch_model.strip()
    if owner and provider == "gemini" and not model:
        # The cloud's rule (onboard_submit): a blank model on Gemini is the free
        # tier's best row, never the provider default's ~20 requests a day.
        model = gemini_limits.batch_recommendation() or ""
    here = os.environ.get("BATCH_PROVIDER", "").strip().lower()
    stays = (req.keep_this_machine and not owner and here != provider
             and here in _THIS_MACHINE_PROVIDERS)
    if owner and provider and not _has_key(provider):
        skipped += ["BATCH_PROVIDER", "BATCH_MODEL"]
    elif not stays:
        _set("BATCH_PROVIDER", provider)
        _set("BATCH_MODEL", model)
    if cli:
        _set("BATCH_CLI", cli)
    # Opt into Gemini free-tier conforming (RPM + TPM pacing, RPD capping).
    # None = the request did not mention it; leave the key alone.
    if req.gemini_free_tier is not None:
        _set("GEMINI_FREE_TIER", "true" if req.gemini_free_tier else "")

    # The user's own rate limits. These go to a JSON file rather than .env: the
    # shape is a per-model table, and flattening it into env vars would need one
    # var per model per dimension. Validated through the same parser a run reads
    # by, so a row the wizard accepts is a row that actually takes effect.
    if req.gemini_limits is not None:
        try:
            gemini_limits.save_user_limits(req.gemini_limits)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(
                status_code=500, detail=f"Could not write {gemini_limits.override_path()}: {exc}"
            ) from exc
        updated.append("GEMINI_LIMITS")

    # Tailoring model/provider (blank = inherit the eval model/provider). Write the
    # tailor provider's API key too when given, so a cross-provider tailor (e.g.
    # evaluate on Gemini, tailor on Anthropic) can authenticate. An ABSENT field
    # (None) is left alone — see LocalConfigRequest for why the two posting
    # screens need that distinction.
    tailor_key = req.tailor_api_key.strip()
    if tailor_key and tailor_provider and tailor_provider in onboard.PROVIDER_SECRETS:
        _set(onboard.PROVIDER_SECRETS[tailor_provider], tailor_key)
    if owner and tailor_provider and not _has_key(tailor_provider):
        skipped += ["TAILOR_PROVIDER", "TAILOR_MODEL"]
    else:
        if tailor_provider is not None:
            _set("TAILOR_PROVIDER", tailor_provider)
        if req.tailor_model is not None:
            _set("TAILOR_MODEL", req.tailor_model.strip())

    sentences = []
    if stays:
        sentences.append(f"Evaluations on this computer stay on {_provider_label(here)}. "
                         "Change that on the Local settings step.")
    if kept:
        sentences.append(_kept_sentence(kept))
    if "BATCH_PROVIDER" in skipped:
        sentences.append(_skipped_sentence(provider))
    if "TAILOR_PROVIDER" in skipped and tailor_provider != provider:
        sentences.append(_skipped_sentence(tailor_provider))
    if owner:
        # Nothing below is the owner's (_OWNER_REFUSED_FIELDS refused each
        # non-empty one above, and an empty one changes nothing on a board).
        return JSONResponse({"ok": True, "updated": updated, "kept": kept,
                             "skipped": skipped, "warning": " ".join(sentences)})

    # Where the browser-agent work-orders land. Setting it creates + seeds the dir
    # (the agent README); blank clears it so run() falls back to output/handoff;
    # absent leaves whatever is configured.
    handoff_dir = "" if req.handoff_out_dir is None else req.handoff_out_dir.strip()
    if req.handoff_out_dir is not None:
        _set("HANDOFF_OUT_DIR", handoff_dir)
    # The submit policy is written BEFORE the folder is seeded: bootstrap
    # rewrites HANDOFF-README.md from the active policy on every call, so the
    # README a Save leaves behind states the policy that Save chose.
    if submit_policy is not None:
        _set(handoff.SUBMIT_POLICY_ENV, submit_policy)
    seed_warning = ""
    if handoff_dir:
        try:
            handoff.bootstrap_handoff_dir(handoff_dir)
        except OSError as e:
            # Best-effort: the .env write (the primary action) succeeded, so don't
            # 500 — just report that the folder couldn't be prepared.
            seed_warning = f"saved, but couldn't create/seed {handoff_dir}: {e}"

    return JSONResponse({"ok": True, "updated": updated, "kept": kept, "skipped": skipped,
                         "warning": " ".join([*sentences, seed_warning]).strip()})


@app.post("/api/onboard/pick-folder")
def pick_folder() -> JSONResponse:
    """Open a native OS folder dialog on this machine (the UI is local) and return
    the chosen path — the "Browse…" button beside the handoff-folder field. Returns
    {"path": ""} when the user cancels; 503 when no picker is available (headless /
    no tkinter), so the field stays a plain typed path."""
    from pipeline.app.folder_picker import pick_directory

    path = pick_directory("Select the browser-agent handoff folder")
    if path is None:
        raise HTTPException(
            status_code=503,
            detail="No folder picker available on this machine — type the path instead.",
        )
    return JSONResponse({"path": path})


class AgentCliRegisterRequest(BaseModel):
    cli: str = ""   # a registry id; blank = the CLI BATCH_CLI resolves to


@app.post("/api/agent-cli/register")
def agent_cli_register(req: AgentCliRegisterRequest) -> JSONResponse:
    """Register the Playwright MCP server (the browser bridge) with one agent
    CLI — the wizard's "Register browser bridge" button. The registry does the
    work (an `mcp add` or a config merge, per CLI) and never raises for a
    missing binary: the install hint comes back as the message instead, so the
    button is safe to press before the CLI is installed. Mutating, so the
    loopback/same-origin guard covers it like every other state-changing route
    — it runs a subprocess or writes under the user's home."""
    cli_id = req.cli.strip().lower()
    if not cli_id:
        cli = agent_cli.resolve_cli()
    elif cli_id in agent_cli.AGENT_CLIS:
        cli = agent_cli.AGENT_CLIS[cli_id]
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown CLI {req.cli!r}. Valid: {', '.join(agent_cli.AGENT_CLIS)}",
        )
    message = agent_cli.register_playwright_mcp(cli)
    return JSONResponse({
        "ok": True, "cli": cli.id, "label": cli.label,
        "installed": agent_cli.cli_available(cli), "message": message,
    })


def _maybe_generate_article_digest(payload: dict, resume_text: str,
                                   provider: str, api_key: str, *, owner: bool = False) -> None:
    """Best-effort: draft career-ops/article-digest.md (the proof-points corpus
    career-ops inlines into every evaluation) from the résumé + the candidate's
    GitHub repo READMEs, using the provider + key just entered. Skips silently
    when there's no key or a non-empty digest already exists; never raises — a
    failed digest must not fail onboarding. A call made prints the spend line."""
    if not (provider and api_key):
        return
    model = (payload.get("batch_model") or "").strip() or None
    calls = 0

    def sent():
        nonlocal calls
        calls += 1
    try:
        # Built here, and only when a digest is wanted, so each request it
        # sends is counted (batch_evaluate._counted): the build lends the
        # typed key to the process for a moment.
        caller = (article_digest._build_caller(provider, api_key, model, on_request=sent)
                  if article_digest.needs_digest(ROOT / "career-ops") else None)
        written = article_digest.generate_and_write(
            ROOT / "career-ops", resume_text, onboard.portfolio_urls(payload),
            caller=caller, provider=provider, api_key=api_key, model=model,
        )
        # One-line signal for troubleshooting "why no digest?": None means we
        # wrote nothing (existing digest kept, no grounding, or the LLM was
        # unavailable). Not an error — onboarding proceeds regardless.
        if written is None:
            print("[onboard] article-digest not generated "
                  "(existing digest kept, no grounding, or LLM unavailable)")
    except Exception as e:
        # best-effort — onboarding succeeds regardless; log so it's not invisible.
        print(f"[onboard] article-digest generation errored (ignored): {e}")
    finally:
        # The model resolve_caller picks when none is given.
        _spend("setup_digest", provider,
               model or os.environ.get("BATCH_MODEL") or PROVIDER_DEFAULTS.get(provider, ""),
               calls, owner=owner, api_key=api_key)


# Wizard fields → repository VARIABLES (readable config, not secrets). The
# digest's thresholds carry their defaults in daily_digest.SETTING_VARS, which
# the workflow falls back to, so a blank field writes nothing and the cloud
# keeps that default. `auto_update_weekly` is the "Keep my copy updated weekly"
# box: update-from-template.yml's schedule proceeds only when the variable is
# exactly "true", so unchecking it in edit mode has to write something other
# than "true" — "false" — rather than leave the earlier "true" standing.
_DIGEST_VARIABLE_FIELDS = {
    "digest_min_score": "DIGEST_MIN_SCORE",
    "digest_limit": "DIGEST_LIMIT",
}
AUTO_UPDATE_VARIABLE = "AUTO_UPDATE_FROM_TEMPLATE"


def _flag(payload: dict, field: str) -> bool | None:
    """A wizard checkbox: "yes"/"no" (how onboard.js serialises them), a bool,
    or None when the payload never mentioned it."""
    if field not in payload:
        return None
    v = payload.get(field)
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in _TRUTHY


def _write_digest_variables(payload: dict, set_variable) -> None:
    for field, name in _DIGEST_VARIABLE_FIELDS.items():
        value = str(payload.get(field) or "").strip()
        if value:
            set_variable(name, value)
    weekly = _flag(payload, "auto_update_weekly")
    if weekly is not None:
        set_variable(AUTO_UPDATE_VARIABLE, "true" if weekly else "false")


def _write_gemini_free_tier_variables(payload: dict, set_variable) -> None:
    """GEMINI_FREE_TIER ("true" | "") and, when the wizard's RPM/TPM/RPD boxes
    carry a number, GEMINI_LIMITS_JSON — the daily's "Write Gemini limits" step
    hands that JSON to gemini_limits verbatim, and a malformed value degrades
    to the built-in table by that module's own rule. The same values reach .env
    and config/gemini-limits.json through save_local_config (the wizard posts
    both), so local runs and the cloud agree on the tier they conform to."""
    free_tier = _flag(payload, "gemini_free_tier")
    if free_tier is not None:
        set_variable("GEMINI_FREE_TIER", "true" if free_tier else "")
    limits = payload.get("gemini_limits")
    if isinstance(limits, dict):
        rows = {
            str(model): {k: v for k, v in row.items() if v not in (None, "")}
            for model, row in limits.items() if isinstance(row, dict)
        }
        rows = {m: r for m, r in rows.items() if r}
        if rows:
            set_variable("GEMINI_LIMITS_JSON", json.dumps(rows))


def _list_words(words: list[str]) -> str:
    """"a", "a and b", "a, b and c"."""
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


# What each secret and variable the Save sends to GitHub is, in a person's
# words, for the sentence a refusal part-way through is said in
# (_refused_part_way): the setup files first (onboard.SETUP_WORDS), then the
# rest in the order the Save sends them. A name not listed is a variable.
_CLOUD_WORDS = {
    **onboard.SETUP_WORDS,
    "PROFILE_MD_B64": "your profile", "PROFILE_MASTER_B64": "your profile",
    "ARTICLE_DIGEST_B64": "your proof points",
    **{secret: "your AI key" for secret in onboard.PROVIDER_SECRETS.values()},
    "BATCH_PROVIDER": "your AI provider and model", "BATCH_MODEL": "your AI provider and model",
    "GEMINI_FREE_TIER": "your free-tier settings", "GEMINI_LIMITS_JSON": "your free-tier settings",
    **{secret: "your digest's delivery settings" for secret in onboard.DIGEST_SECRET_NAMES},
    **{name: "your digest settings" for name in _DIGEST_VARIABLE_FIELDS.values()},
    AUTO_UPDATE_VARIABLE: "your weekly-update setting",
}


# The repository variables the Save sets; every other name it sends is a secret.
_VARIABLE_NAMES = frozenset({"BATCH_PROVIDER", "BATCH_MODEL", "GEMINI_FREE_TIER",
                             "GEMINI_LIMITS_JSON", AUTO_UPDATE_VARIABLE,
                             *_DIGEST_VARIABLE_FIELDS.values()})


def _cloud_words(names: list[str]) -> list[str]:
    return list(dict.fromkeys(_CLOUD_WORDS.get(n, "your copy's settings") for n in names))


def _refused_part_way(saved_here: list[str], took: list[str], refused: str, problem: str,
                      owner: bool) -> str:
    """The 502 for a Save GitHub refused part-way: what this server already
    holds, what GitHub took and what it refused — the Save sends nothing after
    a refusal — and why. Said from what was sent, never as "the cloud keeps
    its old setup" when GitHub had already taken the new one. A group GitHub
    took some of and refused the rest of is said as refused."""
    here = "this board" if owner else "this machine"
    refused_words = _cloud_words([refused])
    took_words = [w for w in _cloud_words(took) if w not in refused_words]
    start = f"Saved on {here}: {_list_words(saved_here) if saved_here else 'your setup'}."
    if not took_words:
        cloud = ("GitHub refused the update, so your copy's daily cloud run keeps its old "
                 "setup until a Save succeeds.")
    else:
        cloud = (f"GitHub took {_list_words(took_words)} but refused "
                 f"{_list_words(refused_words)}, and nothing after that was sent, so your "
                 "copy's daily cloud run uses what GitHub took, with the rest of its old "
                 "setup, until a Save succeeds.")
    return f"{start} {cloud} {problem}"


# What a Save that would replace the copy's cloud setup answers with (409,
# beside `cloud_setup`). The page asks the person, and resends with
# `replace_cloud_setup: true` when they confirm.
def _cloud_setup_sentence(at_risk: list[dict], owner: bool) -> str:
    what = [item["what"] for item in at_risk]
    listed = _list_words(what)
    here = "this board" if owner else "this machine"
    return (f"Your copy already has {listed} saved on GitHub, and {here} doesn't have "
            f"{'it' if len(what) == 1 else 'them'}. Saving now would replace "
            f"{'it' if len(what) == 1 else 'them'} with what you entered here, so nothing "
            "was saved. Choose “Replace what's saved on GitHub” to go ahead.")


@app.post("/api/onboard")
async def onboard_submit(
    request: Request,
    form: str = Form(...),
    resume: UploadFile = File(default=None),
) -> JSONResponse:
    """Generate the profile artifacts from form answers (and optionally a new
    resume) and write them as GitHub secrets. Refuses to write to a public repo.

    Resume + API key are optional on re-submit. If no new resume is uploaded
    and one already exists locally, we reuse it (the user is just tweaking
    config). Same for the API key: a blank value keeps whatever is already in
    GitHub Secrets, avoiding a forced re-paste every edit.

    A Markdown résumé is kept as resumes/resume.md, seeds cv.md as written, and
    is rendered to the PDF application forms are given
    (resume_markdown.ensure_base_pdf). A render that fails does not fail the
    Save; the response's `warnings` says so.

    It holds the board's work slot for its whole run (a second Save or an
    Add-Job meanwhile is a 409), and runs in the threadpool, since node, the
    digest's LLM call and a dozen gh calls take minutes and the UI is one
    worker. It stays one request: the page reads a gateway timeout as "may
    still be finishing" and re-reads the status."""
    try:
        payload = json.loads(form)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="form field is not valid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="form field is not a JSON object")
    # Never saved with the rest: it answers this request, not the next visit.
    replace = _flag(payload, "replace_cloud_setup") or False
    payload.pop("replace_cloud_setup", None)

    provider = (payload.get("provider") or "").strip().lower()
    api_key = (payload.get("api_key") or "").strip()
    if provider and provider not in onboard.PROVIDER_SECRETS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown provider {provider!r}. Valid: {', '.join(onboard.PROVIDER_SECRETS)}",
        )
    owner = _caller_kind(request) == "owner"
    if owner:
        # Before anything is read or written: what the Save runs needs to be on
        # this server, and only its admin can put it there (features.setup).
        blocker = features.first_blocker(features.setup_gaps(ROOT, hosted=True))
        if blocker:
            raise HTTPException(status_code=503, detail=blocker.message)

    # Resume: an upload is read whole here (FastAPI has already spooled the
    # form), refused past the cap the wizard's parse holds it to.
    resume_bytes = await resume.read() if resume is not None else b""
    if len(resume_bytes) > onboard.RESUME_UPLOAD_MAX_BYTES:
        raise _too_big(onboard.RESUME_UPLOAD_MAX_BYTES, "upload a smaller résumé")
    filename = (resume.filename or "").strip() if resume is not None else ""

    return await run_in_threadpool(_save_under_slot, payload, resume_bytes, filename,
                                   provider, api_key, replace=replace, owner=owner)


def _save_under_slot(*args, **kwargs) -> JSONResponse:
    """_save_setup under the work slot, taken and freed in the worker thread:
    the slot's lock is _add_job_lock, which run_local holds for as long as a
    Cancel takes to finish, and waited on from the event loop it would stall
    every request. A request cancelled meanwhile (the proxy gave up) leaves
    the thread to run to its end — anyio's default — so the slot is never
    freed while the Save is still writing."""
    task_id = str(uuid.uuid4())
    _claim_work("setup", task_id)
    try:
        return _save_setup(*args, **kwargs)
    finally:
        _release_work(task_id)


def _save_setup(payload: dict, resume_bytes: bytes, filename: str, provider: str,
                api_key: str, *, replace: bool, owner: bool) -> JSONResponse:
    """onboard_submit's body, off the event loop and under the work slot."""
    # Privacy guard: never write secrets to a public repo.
    try:
        visibility = gh.repo_visibility()
    except gh.GhError as e:
        raise HTTPException(status_code=502, detail=_gh_problem(e, owner, about=None))
    if visibility == "PUBLIC":
        raise HTTPException(
            status_code=409,
            detail=("Target repo is PUBLIC. Make your fork private before onboarding "
                    "so your job search stays off the public Actions tab."),
        )
    # The cloud-overwrite guard, before anything is written — the résumé is
    # stored and its rival formats removed next, so later is too late. A
    # required secret the repo has whose source this machine lacks would be
    # replaced with what the wizard generates from this form alone; refused
    # until the request says to (`replace_cloud_setup`). Listing the secret
    # names doubles as the token's Secrets-read check, so a board token
    # without that permission is told so with nothing written.
    try:
        present = gh.list_secret_names()
    except gh.GhError as e:
        raise HTTPException(status_code=502,
                            detail=f"{_gh_problem(e, owner, about='secrets')} Nothing was saved.")
    at_risk = onboard.cloud_setup_at_risk(ROOT, present, uploading_resume=bool(resume_bytes))
    if at_risk and not replace:
        return JSONResponse(status_code=409, content={
            "detail": _cloud_setup_sentence(at_risk, owner), "cloud_setup": at_risk})

    from pipeline import resume_markdown
    from pipeline import resume_text as _rt

    resume_env = os.environ.get("RESUME_PATH", "")
    resumes_dir = ROOT / "resumes"
    txt_path = resumes_dir / "resume.txt"

    # Resume: prefer a freshly-uploaded file (Markdown/PDF/DOCX/ODT); fall back
    # to the persisted text from a prior submit.
    stored: Path | None = None
    if resume_bytes:
        resume_text = _extract_or_400(onboard.extract_resume_text, resume_bytes, filename,
                                      what="that résumé")
        if not resume_text.strip():
            raise _no_text_found("the resume")
        resumes_dir.mkdir(parents=True, exist_ok=True)
        # Persist under the real extension (resume.pdf / resume.docx /
        # resume.odt / resume.md — .markdown is kept as .md, the one name the
        # probe looks for). Retire sibling formats first: the probe takes the
        # first match, so a stale resume.pdf left beside a fresh resume.docx
        # would keep winning keyword scoring forever (split-brain resume —
        # review bug). The latest upload is THE resume. A Markdown upload leads
        # the probe whatever is beside it, so it retires only the other Markdown
        # spelling: a PDF or DOCX beside it is an export, the upload a failed
        # render falls back to — what that warning tells the person to make.
        suffix = Path(filename).suffix.lower()
        if suffix in _rt.MARKDOWN_SUFFIXES:
            suffix = ".md"
        rivals = _rt.MARKDOWN_SUFFIXES if suffix == ".md" else _rt.IMPORT_SUFFIXES
        for other in rivals:
            if other != suffix:
                (resumes_dir / f"resume{other}").unlink(missing_ok=True)
        stored = resumes_dir / f"resume{suffix}"
        # Re-picking the file already on disk leaves it, and its mtime, alone,
        # so a current render of it is not redone.
        if not (stored.is_file() and stored.read_bytes() == resume_bytes):
            stored.write_bytes(resume_bytes)
        txt_path.write_text(resume_text, encoding="utf-8")
    elif txt_path.exists():
        resume_text = txt_path.read_text(encoding="utf-8")
    else:
        # No upload and no extracted sidecar — but a copy set up outside this
        # wizard still has the resume the filter stage scores against, under
        # RESUME_PATH or resumes/. Extract it rather than demand a re-upload of
        # a file we can already read; resume.txt is what RESUME_TXT_B64 ships,
        # so it has to exist by collect_secret_blobs either way. This is the
        # submit-side half of the step-0 gate fix — without it, edit mode would
        # let a CLI-configured copy reach Submit and then 400 (#145).
        existing = _rt.resolve_resume_path(resume_env, ROOT)
        if not existing.exists():
            raise HTTPException(
                status_code=400,
                detail=("No resume on file — upload a Markdown, PDF, DOCX, or ODT "
                        "résumé on the first onboarding step before submitting."),
            )
        resume_text = _extract_or_400(_rt.extract_resume_text, existing, what=existing.name)
        if not resume_text.strip():
            raise _no_text_found(existing.name)
        resumes_dir.mkdir(parents=True, exist_ok=True)
        txt_path.write_text(resume_text, encoding="utf-8")

    # A Markdown résumé — just uploaded, or already on file — seeds cv.md as
    # written; otherwise every edit-mode Save would rebuild cv.md from plain
    # text and lose the structure the first Save kept.
    in_effect = _rt.resolve_resume_path(resume_env, ROOT)
    resume_markdown_text = onboard.markdown_resume(stored or in_effect)
    warnings: list[str] = []

    def warn(local: str, hosted: str) -> None:
        """A Save that worked, with something to act on. A hosted owner has no
        terminal, browser agent or file on this server to fix it with, and
        `local` may name a path here: they get `hosted`, and the log `local`."""
        if owner:
            print(f"[onboard] {local}")
        warnings.append(hosted if owner else local)

    if stored is not None and in_effect != stored.resolve():
        # The split #278 is about, made visible rather than silent: the filter
        # scores, and the browser agent uploads, what RESUME_PATH names.
        warn(f"RESUME_PATH in .env names {in_effect}, so that file — not the one you just "
             "uploaded — is what the pipeline scores and the browser agent uploads. Clear "
             "RESUME_PATH to use the upload.",
             "Your résumé is saved, but this board is set to read another résumé file, so "
             "that one is what it scores jobs against. Ask whoever runs this server.")
    # The PDF for the résumé in effect, the one upload_resume_path offers.
    # LibreOffice takes seconds, and can wait on the render lock a handoff
    # build in this process holds (this whole body is off the event loop).
    if warning := resume_markdown.ensure_base_pdf(ROOT, in_effect):
        warn(warning, "Your résumé is saved, but this board couldn't make a PDF copy of it. "
                      "Ask whoever runs this server.")

    # Generate artifacts via the shared node generator, then collect base64.
    try:
        generated = onboard.run_generation(
            ROOT, onboard.build_onboarding_json(
                payload, resume_text, resume_markdown_text,
                keep_guidance_file=read_guidance(_career_ops_local()) is None))
        # About the résumé itself, so said alike to everyone and never logged:
        # one can quote a line of it.
        warnings.extend(generated.get("warnings") or [])
        # Best-effort proof-points corpus, written before we snapshot files into
        # secrets so it rides along to the cloud. Never blocks onboarding.
        _maybe_generate_article_digest(payload, resume_text, provider, api_key, owner=owner)
        # The living PROFILE.md the evaluator prefers, seeded now that its
        # sources exist — or replacing the blank one setup left on a copy set up
        # before its CV (#283) — so the upload below carries a real one.
        try:
            handoff.bootstrap_handoff_dir(handoff.default_out_dir(),
                                          career_ops=_career_ops_local())
        except OSError as e:
            warn(f"Couldn't prepare the browser-agent handoff folder ({e}), so PROFILE.md "
                 "wasn't seeded; the next handoff run tries again.",
                 "Your setup is saved, but this board couldn't refresh the profile it keeps "
                 "for its AI features. Ask whoever runs this server.")
        blobs = onboard.collect_secret_blobs(ROOT)
        too_big = onboard.profile_master_too_big()
    except onboard.OnboardError as e:
        if owner:
            # Node's own output is for whoever runs the server.
            print(f"[onboard] profile generation failed: {e}")
            raise HTTPException(
                status_code=500,
                detail=("This board couldn't build your profile from your answers, so "
                        "nothing was sent to GitHub. Try again, and if it keeps happening, "
                        "ask whoever runs this server.")) from None
        raise HTTPException(status_code=500, detail=str(e))

    # Write the artifact secrets, then the provider key (if supplied), then
    # optional vars. Blank api_key means "keep whatever's already in Secrets" —
    # supports the common edit-mode flow where the user only changed search
    # settings, not their provider.
    written: list[str] = []      # the secrets GitHub took
    took: list[str] = []         # and every variable too, in the order sent
    sending: list[str] = [""]    # what is being sent now: what a refusal refused

    def put_secret(name: str, value: str) -> None:
        sending[0] = name
        gh.set_secret(name, value)
        written.append(name)
        took.append(name)

    def put_variable(name: str, value: str) -> None:
        sending[0] = name
        gh.set_variable(name, value)
        took.append(name)

    try:
        for name, b64 in blobs.items():
            put_secret(name, b64)
        if provider and api_key:
            put_secret(onboard.PROVIDER_SECRETS[provider], api_key)
            put_variable("BATCH_PROVIDER", provider)
            model = (payload.get("batch_model") or "").strip()
            if not model and provider == "gemini":
                # A blank model on Gemini means the free tier's best row, not
                # the provider default: PROVIDER_DEFAULTS["gemini"] is a
                # ~20-requests-a-day model on a free key, and a 180-role daily
                # would exhaust it before breakfast. Computed from the limits
                # table (the user's own numbers win), never a baked string.
                model = gemini_limits.batch_recommendation() or ""
            if model:
                put_variable("BATCH_MODEL", model)
        # The free-tier answer is NOT gated on the key, and that asymmetry is
        # the point. BATCH_PROVIDER/BATCH_MODEL say which provider the cloud
        # calls and with what, so a blank key — "keep the saved one" — must not
        # re-point them (`has_provider` is true for ANY provider secret, so the
        # select can read `gemini` on a copy whose cloud runs on something
        # else). GEMINI_FREE_TIER only decides whether Gemini calls are paced
        # and capped, and is inert on every other provider. Edit mode is the
        # normal path once a secret is on the repo: leaving it inside the key
        # block meant the default-CHECKED box wrote nothing on almost every
        # real Save, and the cloud daily then ran a free key unpaced into the
        # 429 the box exists to prevent, while the wizard reported success.
        if provider == "gemini":
            _write_gemini_free_tier_variables(payload, put_variable)
        # Delivery secrets for the daily digest: each non-blank value is written
        # under the name the sender reads; blank keeps the existing secret, the
        # same rule as the API key (edit mode must not need the webhook pasted
        # again). Iterated from the table, so a secret the digest grows reaches
        # the wizard by adding a form field, not a branch here.
        for field, secret_name in onboard.DIGEST_FORM_SECRETS.items():
            value = str(payload.get(field) or "").strip()
            if value:
                put_secret(secret_name, value)
        _write_digest_variables(payload, put_variable)
        # A PROFILE.md too big to send must not leave the one sent before it: the
        # cloud reads that ahead of the CV and profile it was just given. Last,
        # so a refusal here holds nothing else back.
        removed = too_big and "PROFILE_MASTER_B64" in present
        if removed:
            sending[0] = "PROFILE_MASTER_B64"
            gh.delete_secret("PROFILE_MASTER_B64")
    except gh.GhError as e:
        # This server's files are already the new setup, and GitHub has what
        # it took before the refusal: both halves said, and what to do. The
        # names are for the log.
        refused = sending[0]
        print(f"[onboard] GitHub refused {refused} after taking {', '.join(took) or 'nothing'}: "
              f"{e}")
        saved = [words for secret, words in onboard.SETUP_WORDS.items() if secret in blobs]
        about = "secrets" if refused not in _VARIABLE_NAMES else "variables"
        raise HTTPException(
            status_code=502,
            detail=_refused_part_way(saved, took, refused, _gh_problem(e, owner, about=about),
                                     owner))

    if too_big:
        limit = onboard.PROFILE_MASTER_MAX_B64 * 3 // 4 // 1000
        warn(f"PROFILE.md is over the {limit} KB a GitHub secret can hold, so your daily cloud "
             "run scores jobs from your CV and profile settings instead"
             + (", and the older PROFILE.md on GitHub was removed" if removed else "")
             + ". To use it there, shorten PROFILE.md in your handoff folder and Save.",
             "Your setup is saved, but the profile this board keeps has grown too long for "
             "GitHub, so your copy's daily run scores jobs from your CV and answers instead. "
             "Ask whoever runs this server.")

    # Sidecar the (non-sensitive parts of the) payload so the next wizard
    # visit can prefill instead of forcing a full re-fill.
    onboard.save_sidecar(ROOT, payload)

    # The repo's name for the success line. A Save that worked is never a 500
    # for want of it.
    try:
        repo = gh.current_repo()
    except gh.GhError as e:
        print(f"[onboard] saved, but could not read the repo's name back: {e}")
        repo = ""
    return JSONResponse({"ok": True, "repo": repo, "secrets_written": written,
                         "warnings": warnings})


# ── Add-Job: evaluate one job by its link ────────────────────────────────────
# Two routes over one core: the background one the page uses, and the
# synchronous one local callers and tests use. Both run the same pre-flight,
# which refuses everything it can before anything is spent, then the same
# evaluation (`_evaluate_added_job`); they differ only in how they answer.

# One evaluation at a time, in every mode, and never beside a Refresh or a
# Push. The tracker and report numbers are minted from what is on disk with no
# lock (max_tracker_num / max_report_num), so two evaluations in flight read
# the same maximum and write each other's report and row; and a Refresh or a
# Push replaces the tracker wholesale, so one landing between an evaluation's
# mint and its merge renumbers the rows those numbers were counted from. Each
# side REFUSES the other rather than queueing, as Refresh refuses during a
# re-check: the caller is a browser, where a request held open for minutes
# says nothing and a 409 with a sentence says come back.
_add_job_running: str | None = None   # the id of the evaluation holding the slot
_tracker_syncs = 0                    # Refresh and Push requests in progress
_ADD_JOB_BUSY = "Another job is still being evaluated — wait for it to finish."
# What an Add-Job, a local run or a work-order build asked for during a sync is told.
_BOARD_SYNCING = "The board is syncing with the cloud right now — try again in a minute."
_SYNC_DURING_ADD_JOB = "A job is still being evaluated — wait for it to finish, then try again."

# The tasks the page polls: job_id → {status, result?, error?}. Bounded,
# because nothing else ever removes one: the page stops polling a task once it
# finishes, so every finished task would otherwise stay in memory for as long
# as the server runs, which on a hosted board is months. A pending task is
# never evicted (the slot above allows one), and an evicted id answers 404,
# which the page reads as "lost track of it" rather than polling for good.
_ADD_JOB_TASKS_KEPT = 20
_add_job_tasks: dict[str, dict] = {}
_add_job_lock = threading.Lock()   # guards both slots, the sync count and the tasks

# The board's one AI WORK slot, in every mode: (kind, id) of the task holding
# it. The AI tasks a remote owner can start take it — Add-Job (in
# _claim_add_job, beside the evaluation slot above), the Setup Save, an apply
# kit's build, interview prep (_claim_task) and getting an application ready,
# which builds a kit (_claim_application) — and the local-only spenders (the API résumé
# tailor, a tailored work-order build, Run local) do not yet. A second holder
# is refused with a sentence naming the first (_WORK_BUSY) rather than queued,
# as the evaluation slot refuses. One person on one key, often a free row of 20
# requests a day: two at once would split it, and a Save rewrites cv.md,
# profile.yml and PROFILE.md while an evaluation or a kit reads them, and lends
# its typed key to the process for its article digest
# (article_digest._build_caller), which an evaluation then would spend. Refresh
# and Push do not ask: they spend nothing and read none of it, and only
# Add-Job keeps its tracker exclusivity (_no_add_job_in_flight). Held under
# _add_job_lock, so there is no new lock to order.
_work_running: tuple[str, str] | None = None
# What a task asked for while another holds the slot is told, by the holder.
_WORK_BUSY = {
    "add_job": "A job is still being evaluated — try again when it finishes.",
    "setup": "Your Setup save is still running — try again when it finishes.",
    "kit": "An apply kit is still being built — try again when it finishes.",
    "prep": "Interview prep is still being written — try again when it finishes.",
    "application": "An application is still being got ready — try again when it finishes.",
}


def _refuse_while_working() -> None:
    """409 naming the task in the work slot, if any. Call under _add_job_lock."""
    if _work_running is not None:
        raise HTTPException(status_code=409, detail=_WORK_BUSY[_work_running[0]])


def _claim_work(kind: str, task_id: str) -> None:
    """Take the work slot for a task that is not an Add-Job, or 409."""
    global _work_running
    with _add_job_lock:
        _refuse_while_working()
        _work_running = (kind, task_id)


def _release_work(task_id: str) -> None:
    """Free the work slot if `task_id` holds it."""
    global _work_running
    with _add_job_lock:
        if _work_running is not None and _work_running[1] == task_id:
            _work_running = None


# What a provider or model id looks like (a failover chain is ids and commas).
# Anything else is printed as `custom`: the model can be a box the person typed
# in (the Setup digest's), and a line break there would write a forged line
# into the journal, a pasted key a secret.
_SPEND_ID_RE = re.compile(r"[\w.:/@,+-]{1,120}", re.ASCII)


def _spend_id(value: str, keys: tuple[str, ...]) -> str:
    if not value:
        return "-"
    if not _SPEND_ID_RE.fullmatch(value) or any(len(k) >= 8 and k in value for k in keys):
        return "custom"
    return value


def _spend(feature: str, provider: str, model: str, calls: int, *, owner: bool,
           api_key: str = "") -> None:
    """The one journal line a task that spent on a provider prints, so whoever
    runs a board can see what it spent on whose key without a cap: the mode,
    the feature, the provider, the model and how many requests went out. Never
    a key, a name or anything the candidate wrote: an id that is not shaped
    like one, or that holds a key this process has (or `api_key`, one typed
    for this task), is `custom`."""
    if not calls:
        return
    keys = (api_key, *(os.environ.get(v, "").strip() for v in onboard.PROVIDER_SECRETS.values()))
    print(f"[spend] mode={'owner' if owner else 'local'} feature={feature} "
          f"provider={_spend_id(provider, keys)} model={_spend_id(model, keys)} calls={calls}")

# Which status a readiness gap answers with: the candidate's own setup is
# incomplete (409, as the profile check always answered), while every other gap
# is the server not able to do this (503, as a missing provider always was).
_GAP_STATUS = {features.CANDIDATE_PROFILE: 409}

# A posting the server could not read. A hosted owner is told one of these and
# nothing is evaluated: a blind evaluation still costs a call, and its score,
# read off the link alone, looks like a real one. Locally the evaluation goes
# ahead as it always has, with a note saying what it read.
_JD_UNREADABLE = "Couldn't read that page. Paste the job description and try again."
_JD_THROTTLED = ("The job site wouldn't let the server read that page. Paste the job "
                 "description into the box and try again.")
# A hosted owner's paste that cannot be a description (_add_job_preflight).
_PASTE_TOO_SHORT = ("That's too short to be the job description — paste the posting's "
                    "full text.")
_PASTE_IS_A_LINK = ("That's a link, not the job description — paste the posting's "
                    "full text.")
_BARE_LINK_RE = re.compile(r"(?:https?://|www\.)\S*", re.IGNORECASE)

# What a hosted owner is told when the evaluation itself fails. Its own text
# (an SDK error, a stack's last line) is for whoever runs the server, so it goes
# to the server's log instead; a local user sees it, as before.
_OWNER_EVAL_FAILED = ("The AI couldn't finish evaluating this job, so nothing was added — "
                      "try again in a few minutes, and if it keeps happening, ask whoever "
                      "runs this server.")
_OWNER_CRASHED = ("Something went wrong while evaluating this job — try again, and if it "
                  "keeps happening, ask whoever runs this server.")


def _claim_add_job(job_id: str) -> None:
    """Take the one evaluation slot for `job_id`, and the work slot with it, or
    409. A local run is asked about again here, under the lock run_local starts
    one under: the pre-flight's own check comes before the readiness and
    duplicate checks, so a run started in between would otherwise mint numbers
    beside this one."""
    global _add_job_running, _work_running
    with _add_job_lock:
        if _add_job_running is not None:
            raise HTTPException(status_code=409, detail=_ADD_JOB_BUSY)
        _refuse_while_working()
        if _tracker_syncs:
            raise HTTPException(status_code=409, detail=_BOARD_SYNCING)
        _refuse_during_local_run()
        _add_job_running = job_id
        _work_running = ("add_job", job_id)


def _release_add_job(job_id: str) -> None:
    """Free both slots if `job_id` holds them, so a worker run without a claim
    (a test calling it directly) cannot free another task's."""
    global _add_job_running, _work_running
    with _add_job_lock:
        if _add_job_running == job_id:
            _add_job_running = None
        if _work_running == ("add_job", job_id):
            _work_running = None


@contextlib.contextmanager
def _no_add_job_in_flight():
    """Held by Refresh and Push for their whole run, inside
    _no_other_tracker_writer: 409 while an Add-Job is in flight, and an Add-Job
    asked for meanwhile is refused in turn. The count it raises is also what a
    local run and a work-order build ask about (_refuse_during_sync)."""
    global _tracker_syncs
    with _add_job_lock:
        if _add_job_running is not None:
            raise HTTPException(status_code=409, detail=_SYNC_DURING_ADD_JOB)
        _tracker_syncs += 1
    try:
        yield
    finally:
        with _add_job_lock:
            _tracker_syncs -= 1


def _refuse_during_sync() -> None:
    """409 while a Refresh or a Push is in flight: the count they raise under
    _add_job_lock before asking about the other writers, read under it."""
    with _add_job_lock:
        if _tracker_syncs:
            raise HTTPException(status_code=409, detail=_BOARD_SYNCING)


def _set_add_job_task(job_id: str, task: dict) -> None:
    with _add_job_lock:
        # Re-inserted, so the dict's order is the order tasks last changed.
        _add_job_tasks.pop(job_id, None)
        _add_job_tasks[job_id] = task
        finished = [k for k, v in _add_job_tasks.items() if v.get("status") != "pending"]
        for k in finished[:-_ADD_JOB_TASKS_KEPT]:
            del _add_job_tasks[k]


class _JdUnreadable(Exception):
    """The posting could not be read well enough to evaluate. `sentence` is what
    a hosted owner is told; `why` is the short reason a local note quotes;
    `text` is whatever description did come back, which a local evaluation
    uses; `status` is the HTTP status a refusal carries; `closed` is why the
    posting looks closed, said for a person, when the page that said so was
    the posting itself (a closure banner, which a closed LinkedIn posting
    shows above its whole description) — then `text` may be the description.
    A closure read off some other page (a 404, an error redirect, a list of
    jobs) leaves it empty, since that page's text is not the posting's."""

    def __init__(self, sentence: str, why: str, text: str = "", status: int = 502,
                 closed: str = ""):
        super().__init__(sentence)
        self.sentence, self.why, self.text, self.status = sentence, why, text, status
        self.closed = closed


def _closed_because(reason: str) -> str:
    """classify_liveness's reason for "expired", said for a person: its body
    reason quotes the page and its listing-page one a pattern. An unknown shape is
    passed through, so a reason screen.py adds later still says something."""
    if reason.startswith("body:"):
        return "the page says it's no longer open"
    if reason.startswith("listing page:"):
        return "the link now opens a list of jobs instead"
    if reason.startswith("error redirect:"):
        return "the site sends that link to an error page"
    return reason


# How long reading a posting may take in all, which requests' own `timeout` is
# not: that bounds each connect and each read, so a page that sends a byte
# every few seconds, or a link to a large file, keeps the fetch going for as
# long as the far end likes — while the evaluation holds the slot above, so
# every Add-Job, Refresh and Push is refused until a restart. Well above what a
# real posting takes, which is a few seconds. Read at call time, so a test can
# shorten it.
_JD_FETCH_DEADLINE = 45.0
_JD_TOO_SLOW = ("That page took too long to load. Paste the job description and try "
                "again.")


def _fetch_by_deadline(fetch_url: str, *, timeout: int, public_only: bool,
                       deadline: float):
    """fetch_and_classify's answer for `fetch_url`, or None when it has not come
    back within `deadline` seconds. Its exceptions are raised here, as a direct
    call would raise them.

    The fetch runs in a thread of its own, and one that misses the deadline is
    abandoned rather than stopped: nothing outside fetch_and_classify can reach
    its socket. It ends when the far end stops sending or a read times out, and
    its answer is dropped; a daemon thread, so it never holds the process
    open. An owner's fetch (`public_only`) bounds itself as well — screen's
    `_PUBLIC_FETCH_SECONDS` for the whole chain, then an abort, and a body cap
    — so on a hosted board an abandoned thread ends at most that long after it
    began, plus whatever connect attempt is under way then, which an abort
    cannot reach (each lasts up to `timeout`, one per address the name
    resolves to), plus classifying the page it read, which no deadline can
    stop and which the cap bounds because screen's patterns are linear in the
    page. That bound is screen's and not this deadline: when it is the
    longer of the two, the thread outlives the slot it was holding, reading
    into a capped buffer nobody will look at. The unguarded local fetch has no
    such bound, and reads until the far end stops."""
    answer: dict = {}
    finished = threading.Event()

    def fetch():
        try:
            answer["value"] = fetch_and_classify(fetch_url, timeout=timeout,
                                                 public_only=public_only)
        except BaseException as exc:  # handed to the caller, which sorts them
            answer["error"] = exc
        finally:
            finished.set()

    threading.Thread(target=fetch, name="add-job-fetch", daemon=True).start()
    if not finished.wait(deadline):
        return None
    if "error" in answer:
        raise answer["error"]
    return answer["value"]


def _fetch_jd(url: str, *, public_only: bool = False, timeout: int = 20,
              deadline: float | None = None) -> str:
    """The job description behind `url`, or _JdUnreadable saying why there is
    none worth evaluating.

    LinkedIn jobs are read through the guest endpoint, which has no login wall
    (screen.linkedin_guest_jd_url says which links name one: a job-alert
    email's and a search page's too). `public_only` is a hosted
    owner's request: the fetch goes through net_guard, redirects included, so a
    link cannot be a way to read the household's own services. This used to
    swallow every failure into "", a missing `requests` included, and the
    evaluation then scored the job from its link alone with nothing anywhere
    saying so. `deadline` bounds the whole fetch (_JD_FETCH_DEADLINE by
    default)."""
    fetch_url = linkedin_guest_jd_url(url) or url
    deadline = _JD_FETCH_DEADLINE if deadline is None else deadline
    try:
        fetched = _fetch_by_deadline(fetch_url, timeout=timeout, public_only=public_only,
                                     deadline=deadline)
    except net_guard.BlockedURL as exc:
        raise _JdUnreadable(exc.reason, exc.reason, status=400) from None
    except ImportError:
        raise _JdUnreadable(features.NO_LINKS, "the requests package isn't installed") from None
    except Exception as exc:
        raise _JdUnreadable(_JD_UNREADABLE, f"{type(exc).__name__}: {exc}") from None
    if fetched is None:
        raise _JdUnreadable(_JD_TOO_SLOW, f"the page took more than {deadline:g} s to load",
                            status=504)
    result, reason, body = fetched
    text = extract_description(body)
    if result == "expired":
        closed = _closed_because(reason)
        # Only a closure banner is read off the posting's own page; a 404, an
        # error redirect and a listing page are some other page, whatever its
        # length, so their text is never the description (_JdUnreadable.closed).
        on_posting = reason.startswith("body:")
        raise _JdUnreadable(f"This posting looks closed ({closed}).",
                            f"the posting looks closed: {closed}", text,
                            closed=closed if on_posting else "")
    if result == "throttled":
        raise _JdUnreadable(_JD_THROTTLED, f"the site wouldn't serve it: {reason}", text)
    # screen's own floor for a page worth judging: a real description is longer,
    # and what is shorter is a sign-in shell, an error page or nothing at all.
    if len(text) < _MIN_CONTENT_CHARS:
        raise _JdUnreadable(_JD_UNREADABLE, "the page had almost no text" if body else reason,
                            text)
    return text


def _load_eval_system_prompt(*, hosted: bool = False) -> str:
    """Load the evaluation system prompt from the local career-ops install.

    Delegates to the shared eval_system_prompt builder so the UI add-job eval
    resolves the candidate profile identically to `--evaluate-batch` — the living
    PROFILE.md when present, else the seed files (see add_job's parity contract).
    The 409 guard is features' profile check, worded as features words it: the
    pre-Setup message locally, the ask-the-admin one for a hosted owner."""
    co = _career_ops_local()
    gap = features.profile_gap(co, hosted=hosted)
    if gap:
        raise HTTPException(status_code=409, detail=gap.message)
    return eval_system_prompt(co)


class AddJobRequest(BaseModel):
    url: str
    company: str = ""
    role: str = ""
    # A description the person pasted. When given, nothing is fetched; the URL
    # is still required, since it is the row's posting link.
    jd_text: str = ""


class _AddJobPlan(NamedTuple):
    url: str
    company: str
    role: str
    jd_text: str
    provider: str
    owner: bool


def _row_with_posting(url: str) -> dict | None:
    """The tracker row whose posting is `url`, if any. Its newest evaluation's
    URL (data.extract_url), the one every other reader of a row takes, each
    read as a posting (screen.posting_key) however its link is spelled."""
    key = posting_key(url)
    for row in data.load_jobs(_career_ops())["rows"]:
        posted = data.extract_url(row.get("notes", ""))
        if posted and posting_key(posted) == key:
            return row
    return None


def _add_job_preflight(req: AddJobRequest, request: Request) -> _AddJobPlan:
    """Everything that can refuse an Add-Job before it costs anything, answered
    in the request so the page shows it in the form; the evaluation's arguments
    when nothing does. Readiness is features' answer, which the page's own
    button reads, so the two cannot disagree. Only a remote owner gets the
    hosted checks: a local user's evaluation has always gone ahead with a merge
    that could not run, and been told so afterwards."""
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    owner = _caller_kind(request) == "owner"
    if owner:
        try:
            net_guard.check_url(url)
        except net_guard.BlockedURL as exc:
            raise HTTPException(status_code=400, detail=exc.reason) from None
    _refuse_during_local_run()
    gaps = features.add_job_gaps(_career_ops_local(), hosted=owner)
    blocker = features.first_blocker(gaps)
    if blocker:
        raise HTTPException(status_code=_GAP_STATUS.get(blocker.code, 503),
                            detail=blocker.message)
    # Before anything about the paste, which the answer does not depend on: an
    # owner told to paste the full text first was then told the job was there.
    if owner:
        row = _row_with_posting(url)
        if row:
            which = ", ".join(filter(None, [
                f"#{row.get('report_num') or row.get('num')}",
                " — ".join(filter(None, [row.get("company"), row.get("role")]))]))
            raise HTTPException(status_code=409,
                                detail=f"That job is already on your board ({which}).")
    # Capped where screen caps a fetched one, so a paste and a fetch reach the
    # prompt at the same size.
    jd_text = req.jd_text.strip()[:_MAX_DESCRIPTION_CHARS]
    if owner and not jd_text and any(g.code == features.REQUESTS for g in gaps):
        raise HTTPException(status_code=400, detail=features.NO_LINKS)
    # The fetch's own floor, held to a paste too: an owner is never evaluated
    # blind, and the likeliest wrong paste is the link again, which scored
    # from nothing looks like a real score. A link is refused at any length,
    # since a tracking-laden one can outrun the floor.
    if owner and jd_text:
        if _BARE_LINK_RE.fullmatch(jd_text):
            raise HTTPException(status_code=400, detail=_PASTE_IS_A_LINK)
        if len(jd_text) < _MIN_CONTENT_CHARS:
            raise HTTPException(status_code=400, detail=_PASTE_TOO_SHORT)
    return _AddJobPlan(url, req.company.strip(), req.role.strip(), jd_text,
                       _detect_provider(), owner)


class _LlmCallFailed(Exception):
    """The provider call raised; its text is the call's own, which the
    synchronous route quotes as it always has."""


def _merge_note(apps_md: Path, report_num: str, owner: bool, queued: bool) -> str:
    """What to say when the merge was not clean. run_merge_tracker's False
    covers three cases a person needs told apart: this role is still `queued`,
    it was merged but the board kept another evaluation of it, or it landed and
    something else in the queue was refused (a kept refusal makes every merge
    unclean until someone deals with it)."""
    try:
        landed = any(r.get("report_num") == report_num
                     for r in data.parse_applications(apps_md))
    except Exception:  # a tracker that will not parse is not one the role is in
        landed = False
    if owner:
        if landed:
            return ("It's on your board, but the server's tracker needs a look. Ask whoever "
                    "runs this server to check it.")
        return ("It was evaluated but isn't on your board yet. Ask whoever runs this server "
                "to check it.")
    if landed:
        return ("It was added, but another addition in career-ops/batch/tracker-additions "
                "could not be merged — the terminal running the UI says why.")
    if not queued:
        return ("The report was written, but the board did not take this evaluation. The "
                "terminal running the UI says why and what to do.")
    return ("It's queued in career-ops/batch/tracker-additions, and the next merge or "
            "pipeline run adds it to the board — the terminal running the UI says why it "
            "didn't merge now.")


def _evaluate_added_job(plan: _AddJobPlan) -> dict:
    """Read the posting unless one was pasted, evaluate it, write the report and
    tracker row, merge; returns the result the page shows. An HTTPException is a
    sentence for the person; _LlmCallFailed and IncompleteResponse are the
    evaluation failing, with nothing written; anything else is a bug.

    Reuses the batch evaluator's prompt and result writer, so a role added here
    is indistinguishable from a pipeline-sourced one."""
    jd_text, jd_note = plan.jd_text, ""
    # Whether jd_text is the posting's own description — pasted, read whole, or
    # read under a closure banner on the posting's page — rather than whatever
    # another page held, which is evaluated locally with a note but not kept.
    jd_is_posting = True
    if not jd_text:
        try:
            jd_text = _fetch_jd(plan.url, public_only=plan.owner)
        except _JdUnreadable as exc:
            if plan.owner:
                raise HTTPException(status_code=exc.status, detail=exc.sentence) from None
            jd_text = exc.text
            jd_is_posting = bool(exc.closed) and len(jd_text) >= _MIN_CONTENT_CHARS
            if exc.closed and len(jd_text) >= _MIN_CONTENT_CHARS:
                # A banner on the posting's own page, with the description
                # read in full under it (a closed LinkedIn posting keeps its
                # JD), so pasting it again buys nothing; what the person needs
                # to know is the closure. Any other closure's text is another
                # page's, and gets the note below whatever its length.
                jd_note = (f"This posting looks closed ({exc.closed}) — check it's still "
                           "open before you apply.")
            else:
                jd_note = (f"Couldn't read the job description ({exc.why}), so the score "
                           "may be off — paste the description and evaluate again for a "
                           "better one.")
    system = _load_eval_system_prompt(hosted=plan.owner)

    co = _career_ops_local()
    apps_md = co / "data" / "applications.md"
    reports_dir = co / "reports"
    tracker_dir = co / "batch" / "tracker-additions"
    # The batch state too: an --evaluate-batch run assigns every pending job's
    # numbers before writing any report, so files and tracker alone undercount.
    state = load_state(co / BATCH_API_STATE)
    tracker_num = max_tracker_num(apps_md, state) + 1
    report_num = str(max_report_num(reports_dir, state, apps_md) + 1).zfill(3)
    today = evaluation_day()
    job_meta = {
        "id":          f"manual-{tracker_num}",
        "url":         plan.url,
        "company":     plan.company,
        "role":        plan.role,
        "report_num":  report_num,
        "tracker_num": tracker_num,
        "jd_text":     jd_text,
    }

    model = os.environ.get("BATCH_MODEL") or PROVIDER_DEFAULTS[plan.provider]
    calls = 0

    def sent():
        # Each request the provider is sent, a failover chain's every member
        # and every retry (batch_evaluate._counted), not each call into it.
        nonlocal calls
        calls += 1
    try:
        caller = _build_caller(plan.provider, model, on_request=sent)
    except cli_caller.CliNotReady as exc:
        raise _LlmCallFailed(str(exc)) from exc
    try:
        response_text = _call_with_retry(caller, system, build_user_message(job_meta, today))
    except Exception as exc:
        raise _LlmCallFailed(str(exc)) from exc
    finally:
        _spend("add_job", plan.provider, model, calls, owner=plan.owner)

    reports_dir.mkdir(parents=True, exist_ok=True)
    tracker_dir.mkdir(parents=True, exist_ok=True)
    result = write_job_result(response_text, job_meta, reports_dir, tracker_dir, today)
    # Kept in the opening's kit, the one place a description read here is
    # cached: an apply kit built for this role later tailors from it rather
    # than from the report alone. Best effort. Under the role the addition
    # carries — the title merge-tracker gives the new row, and so the one its
    # kit is keyed by when the link is a careers page several openings share.
    if jd_is_posting:
        added = addition_row(read_addition(tracker_dir / result["tracker_file"])) or {}
        kit_files.save_jd(co, plan.url, added.get("role") or plan.role, jd_text)
    # True only when the whole queue merged cleanly, so an older kept refusal
    # makes it False too (#240). Not fatal: an unmerged addition stays queued
    # in tracker-additions for the next merge, and list_jobs reads the local
    # tracker directly, so a row that did merge shows on the next loadJobs().
    merged = run_merge_tracker(co)
    summary = result["summary"]
    out = {
        "report_num":  summary.get("report_num", report_num),
        "tracker_num": tracker_num,
        "company":     summary.get("company", plan.company),
        "role":        summary.get("role", plan.role),
        "score":       summary.get("score"),
        "merged":      merged,
    }
    if not merged:
        out["merge_note"] = _merge_note(apps_md, report_num, plan.owner,
                                        queued=(tracker_dir / result["tracker_file"]).exists())
    if jd_note:
        out["jd_note"] = jd_note
    return out


@app.post("/api/jobs/add")
def add_job(req: AddJobRequest, request: Request) -> JSONResponse:
    """Fetch, evaluate, and add a manually-entered job to the tracker, in the
    request — evaluation takes 20-60 s depending on the provider. Local callers
    only: a remote owner's page uses the background route below."""
    plan = _add_job_preflight(req, request)
    job_id = f"sync-{uuid.uuid4()}"
    _claim_add_job(job_id)
    try:
        result = _evaluate_added_job(plan)
    except _LlmCallFailed as exc:
        raise HTTPException(status_code=502, detail=f"LLM evaluation failed: {exc}") from exc
    except IncompleteResponse as exc:
        # Nothing was written (#204).
        raise HTTPException(status_code=502,
                            detail=f"LLM evaluation was incomplete: {exc}") from exc
    finally:
        _release_add_job(job_id)
    return JSONResponse({"ok": True, **result, "provider": plan.provider})


def _add_job_error(exc: Exception, owner: bool) -> str:
    """The task error the page shows for `exc`. Our own refusals are already
    sentences. Anything else is a developer's text: a local user sees it as
    before, and a hosted owner gets a sentence while the text goes to the
    server's log, where the person who can act on it will look."""
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    if not owner:
        return str(exc)
    print(f"[ui] Add-Job failed: {type(exc).__name__}: {exc}")
    if isinstance(exc, (_LlmCallFailed, IncompleteResponse)):
        return _OWNER_EVAL_FAILED
    return _OWNER_CRASHED


def _run_add_job(job_id: str, url: str, company: str, role: str, *, jd_text: str = "",
                 provider: str | None = None, owner: bool = False) -> None:
    """The background evaluation. The slot is freed whatever happens, since a
    crashed evaluation that kept it would refuse every Add-Job, Refresh and
    Push until a restart; and freed before the result is published, so a page
    that sees this one finish can start the next at once."""
    plan = _AddJobPlan(url, company, role, jd_text, provider or _detect_provider(), owner)
    try:
        task = {"status": "done", "result": _evaluate_added_job(plan)}
    except Exception as exc:
        task = {"status": "error", "error": _add_job_error(exc, owner)}
    finally:
        _release_add_job(job_id)
    _set_add_job_task(job_id, task)


@app.post("/api/jobs/add-async")
def add_job_async(req: AddJobRequest, request: Request) -> JSONResponse:
    """Start a background add-job evaluation and return its id at once; the
    page polls /api/jobs/add-status/{job_id}."""
    plan = _add_job_preflight(req, request)
    job_id = str(uuid.uuid4())
    _claim_add_job(job_id)
    _set_add_job_task(job_id, {"status": "pending"})
    try:
        threading.Thread(
            target=_run_add_job,
            args=(job_id, plan.url, plan.company, plan.role),
            kwargs={"jd_text": plan.jd_text, "provider": plan.provider, "owner": plan.owner},
            daemon=True,
        ).start()
    except BaseException:
        # No worker to free the slot, so free it here.
        _release_add_job(job_id)
        with _add_job_lock:
            _add_job_tasks.pop(job_id, None)
        raise
    return JSONResponse({"job_id": job_id})


@app.get("/api/jobs/add-status/{job_id}")
def add_job_status(job_id: str) -> JSONResponse:
    with _add_job_lock:
        task = _add_job_tasks.get(job_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    return JSONResponse(task)


# ── Apply kit ────────────────────────────────────────────────────────────────
# One tracker row's kit — the posting, a tailored résumé or the person's own,
# a cover letter, the standing answers — built on the server for the person to
# apply by hand (pipeline/apply_kit.py decides what a kit is). Three routes
# after the owner-route recipe: a fixed-path POST that starts a build and
# answers its task id at once, the one task poll, and the kit's state with its
# files by kit key. All three reads are the owner's and the machine's only
# (_KIT_READS): a kit is a résumé, a pay target and a work authorization.

# The background tasks the page polls (pipeline/app/tasks.py). One per module,
# so a test that reloads this module starts with none.
_tasks = tasks.Registry(kept=20)
_KIT = "kit"
_KIT_NO_LINK = ("This role has no posting link in its tracker notes, so there's no kit to "
                "build for it.")
_KIT_AGAIN = "open the kit again"
_OWNER_KIT_CRASHED = ("Something went wrong while building the kit — try again, and if it "
                      "keeps happening, ask whoever runs this server.")
_KIT_FILE_GONE = "That file isn't in this kit any more — build the kit again."
_KIT_NO_SUCH_FILE = "An apply kit has no file of that kind."


class KitBuildRequest(BaseModel):
    num: str
    # The row's identity as the board showed it, as a status write sends it
    # (StatusChange): a tab left open across a Refresh would otherwise build,
    # and pay for, a kit for whichever row took the number.
    company: str | None = None
    role: str | None = None
    url: str | None = None
    req: str | None = None
    force_resume: bool = False
    force_cover: bool = False
    tailor_below_line: bool = False


def _claim_task(kind: str, key: str) -> tuple[str, bool]:
    """(task id, whether this call started it) for a background task of
    `kind` about `key` — a kit build about its kit (kit_files.kit_key: the
    opening, so two openings a careers page shares are two kits), a prep about
    its file and evaluation (_prep_key). One already running for it is that
    task — answered with its id, so a second click or a second tab watches the
    first rather than being refused. Otherwise the work slot, or 409 naming
    what holds it.

    A local run is not asked about: unlike Add-Job, neither mints a report or
    tracker number, and the UI's Run local renders nothing (it never passes
    --handoff), so they share nothing a task could collide on."""
    global _work_running
    with _add_job_lock:
        running = _tasks.pending_for(kind, key)
        if running is not None:
            return running, False
        _refuse_while_working()
        task_id = _tasks.create(kind, key)
        _work_running = (kind, task_id)
    return task_id, True


def _start_worker(task_id: str, target, *args, **kwargs) -> None:
    """Run `target(*args, **kwargs)` on a daemon thread for a task that holds
    the work slot. A thread that cannot start has no worker to free the slot,
    so it is freed here, and the task forgotten."""
    try:
        threading.Thread(target=target, args=args, kwargs=kwargs, daemon=True).start()
    except BaseException:
        _release_work(task_id)
        _tasks.discard(task_id)
        raise


def _end_task(task_id: str, outcome: tuple[str, object]) -> None:
    """Free the work slot, then publish ("done", result) or ("error",
    sentence): freed first, as Add-Job's is, so a page that sees one task end
    can start the next at once."""
    _release_work(task_id)
    if outcome[0] == "done":
        _tasks.finish(task_id, outcome[1])
    else:
        _tasks.fail(task_id, str(outcome[1]))


def _run_kit_build(task_id: str, row: dict, *, force_resume: bool, force_cover: bool,
                   tailor_below_line: bool, owner: bool) -> None:
    """The background build. The slot is freed whatever happens, and before
    the outcome is published, as Add-Job's is; a failure the build did not
    turn into a sentence itself is a developer's text, which a local user sees
    and a hosted owner does not (it goes to the log)."""
    def spent(provider: str, model: str, calls: int) -> None:
        _spend(_KIT, provider, model, calls, owner=owner)

    outcome: tuple[str, object] = ("error", _OWNER_KIT_CRASHED)
    try:
        outcome = ("done", apply_kit.build(
            _career_ops_local(), ROOT, row, force_resume=force_resume, force_cover=force_cover,
            tailor_below_line=tailor_below_line, hosted=owner, public_only=owner,
            on_step=lambda label: _tasks.step(task_id, label), spend=spent))
    except Exception as exc:
        print(f"[kit] build failed: {type(exc).__name__}: {exc}")
        if not owner:
            outcome = ("error", f"The kit could not be built ({type(exc).__name__}: {exc}).")
    finally:
        _end_task(task_id, outcome)


def _refuse_never_apply(row: dict) -> None:
    """409 for a role at an employer on the person's never-apply list, before
    anything is prepared or handed over."""
    if row.get("never_apply"):
        raise HTTPException(status_code=409, detail=never_apply.REFUSAL.format(
            company=row.get("company") or "This employer"))


@app.post("/api/kit/build")
def kit_build(req: KitBuildRequest, request: Request) -> JSONResponse:
    """Start building one row's apply kit; answers {"task_id"} at once, and the
    page polls /api/tasks/{task_id}. Everything that can refuse does so first:
    the row as the board showed it (409), a posting link (400), the kit's
    readiness (features.kit_gaps, the sentence the page shows beside the build
    buttons), the work slot (409). The same kit already building answers that
    build's id.

    Readiness refuses only a build that would spend (apply_kit.would_spend): a
    missing key does not stop a kit whose parts are all current, or a
    held-back role's own résumé and answers, which call nothing; and with no
    profile such a build stops at its first step with the same sentence."""
    owner = _caller_kind(request) == "owner"
    row = _resolve_row(req.num, req.company, req.role, req.url, req.req,
                       again=_KIT_AGAIN, overlaid=True)
    job = job_for_row(row)
    if job is None:
        raise HTTPException(status_code=400, detail=_KIT_NO_LINK)
    _refuse_never_apply(row)
    co = _career_ops_local()
    blocker = features.first_blocker(features.kit_gaps(co, hosted=owner))
    if blocker and apply_kit.would_spend(co, row, force_resume=req.force_resume,
                                         force_cover=req.force_cover,
                                         tailor_below_line=req.tailor_below_line):
        raise HTTPException(status_code=_GAP_STATUS.get(blocker.code, 503),
                            detail=blocker.message)
    task_id, started = _claim_task(_KIT, kit_files.kit_key(job.url, job.role))
    if started:
        _start_worker(task_id, _run_kit_build, task_id, row, force_resume=req.force_resume,
                      force_cover=req.force_cover, tailor_below_line=req.tailor_below_line,
                      owner=owner)
    return JSONResponse({"task_id": task_id})


@app.get("/api/tasks/{task_id}")
def task_status(task_id: str) -> JSONResponse:
    """A background task's progress: its kind, `pending`/`done`/`error`, the
    steps it has reached, the seconds it has run, and then its result or the
    sentence saying why it failed. Nothing personal: a kit build's result is
    what the kit now holds and why, a prep's the report it was written from,
    and each is read from its own route. An unknown or long-finished id is
    404."""
    task = _tasks.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Unknown task")
    body = {"kind": task["kind"], "status": task["status"], "steps": task["steps"],
            "elapsed": round(task["elapsed"], 1)}
    if task["status"] == tasks.DONE:
        body["result"] = task.get("result")
    elif task["status"] == tasks.ERROR:
        body["error"] = task.get("error", "")
    return JSONResponse(body)


@app.get("/api/kit/{num}")
def kit_view(num: str, request: Request, company: str | None = None, role: str | None = None,
             url: str | None = None, req: str | None = None) -> JSONResponse:
    """One row's kit as it stands (apply_kit.kit_state — read, nothing built,
    fetched or rendered), the id of a build running for it (`building`, so a
    page reloaded mid-build finds it again), and the kit feature's readiness
    (`feature`, as /api/capabilities says it). The row by its number and the
    identity the board showed, as a status write's (409 when they no longer
    name one row)."""
    owner = _caller_kind(request) == "owner"
    row = _resolve_row(num, company, role, url, req, again=_KIT_AGAIN, overlaid=True)
    co = _career_ops_local()
    try:
        state = apply_kit.kit_state(co, ROOT, row, hosted=owner)
    except ValueError:
        raise HTTPException(status_code=400, detail=_KIT_NO_LINK) from None
    state["building"] = _tasks.pending_for(_KIT, state["key"])
    state["feature"] = features.kit_feature(co, hosted=owner)
    # Never cached, as the kit's files are not: it holds the whole letter and
    # the pay and work-authorization answers, on what may be a shared phone.
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


class KitAnswerRequest(BaseModel):
    num: str
    company: str | None = None
    role: str | None = None
    url: str | None = None
    req: str | None = None
    id: str
    # The question as the page showed it: a kit built again since may have
    # another under the same id.
    question: str
    answer: str                      # blank forgets the approved one


@app.post("/api/kit/answer")
def kit_answer(req: KitAnswerRequest) -> JSONResponse:
    """Save the person's own or approved answer to one of a kit's questions
    (form_answers.approve), and answer the questions as they now stand. Calls
    no AI. The row as the board showed it (409), then form_answers' refusals,
    each a sentence (400)."""
    row = _resolve_row(req.num, req.company, req.role, req.url, req.req,
                       again=_KIT_AGAIN, overlaid=True)
    job = job_for_row(row)
    if job is None:
        raise HTTPException(status_code=400, detail=_KIT_NO_LINK)
    co = _career_ops_local()
    try:
        form_answers.approve(co, job, id=req.id, label=req.question, answer=req.answer)
    except form_answers.NotSaved as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except OSError as exc:
        print(f"[kit] an approved answer was not saved ({type(exc).__name__}: {exc})")
        raise HTTPException(status_code=500, detail="Your answer couldn't be saved. Try again.") from None
    return JSONResponse(apply_kit.questions(co, job), headers={"Cache-Control": "no-store"})


@app.get("/api/kit/file/{key}/{kind}")
def kit_file(key: str, kind: str, request: Request) -> FileResponse:
    """One file of a kit, by its kit key (KEY_RE, and a kit folder that
    exists) and kind (apply_kit.KINDS) — never a filename from the browser:
    the server derives the path and the name it is saved under. Sent as an
    attachment and never cached: a résumé on a shared phone. A hosted owner's
    own résumé must be inside this checkout (apply_kit.kit_file). A kind that
    is none of the three is a 404 with a sentence, as a bad key is — not a
    validation list."""
    if kind not in apply_kit.KINDS:
        raise HTTPException(status_code=404, detail=_KIT_NO_SUCH_FILE)
    owner = _caller_kind(request) == "owner"
    found = apply_kit.kit_file(_career_ops_local(), ROOT, key, kind, owner=owner)
    if found is None:
        raise HTTPException(status_code=404, detail=_KIT_FILE_GONE)
    path, media_type, name = found
    return FileResponse(str(path), media_type=media_type, filename=name,
                        headers={"Cache-Control": "no-store"})


# ── Applications ─────────────────────────────────────────────────────────────
# One role's application: its form filled in on this server, shown to the
# person, and sent when they approve it, or by itself where they switched Auto
# on (_auto_tick, below). pipeline/apply_form.py decides,
# pipeline/application_card.py is what the page shows. Every rule that stops
# one is in apply_form and applications, and each refusal is a sentence for the
# person (applications.Refused), so the routes only hand them on. Three of them
# work in the background, one at a time for each application: `start` reads the
# form and builds the kit, so it takes the board's AI slot; `fill` and `send` use
# no AI, and wait their turn for the one browser, so several can be approved in
# a row. Reads are the owner's and the machine's only (_APPLICATION_READS), and
# nothing here logs a company, a question or an answer: an exception's text can
# hold a path with a name in it, so only its kind is printed.

_APPLICATION = "application"
_APPLICATION_AGAIN = "open the application again"
_APPLICATION_TURN = float(applications.LONGEST_WAIT)
_APPLICATION_DOING = {
    "start": "This application is still being got ready. Try again when that finishes.",
    "fill": "This form is still being filled in. Try again when that finishes.",
    "send": "This application is on its way out. Wait for it to finish.",
}
_APPLICATION_CRASHED = ("Something went wrong with this application. Open it again: it says whether "
                        "anything was sent.")


class ApplicationRequest(BaseModel):
    """The row, by its number and the identity the board showed (StatusChange)."""
    num: str
    company: str | None = None
    role: str | None = None
    url: str | None = None
    req: str | None = None


class ApplicationStartRequest(ApplicationRequest):
    again: bool = False              # Try again on one the employer's site wanted a code for


class ApplicationAnswerRequest(ApplicationRequest):
    id: str
    question: str                    # as the page showed it
    answer: str                      # blank leaves the question alone


class ApplicationAgreeRequest(ApplicationRequest):
    text: str                        # the whole line they said yes to


class ApplicationSelfIdRequest(ApplicationRequest):
    answers: dict[str, str]          # by question id; blank forgets one


class ApplicationSendRequest(ApplicationRequest):
    shown: str                       # the card's digest of what they approved


class ApplicationCodeRequest(ApplicationRequest):
    code: str                        # from their email; blank to finish it by hand


class ApplicationStopRequest(BaseModel):
    stopped: bool


class UsualAnswerRequest(BaseModel):
    fact: str                        # one of usual_answers.FACTS, or "about": what they say of themselves
    value: dict[str, str | bool] | None = None       # None forgets it


def _application_row(req) -> tuple[dict, str]:
    """(the row, its application's name among this board's tasks)."""
    row = _resolve_row(req.num, req.company, req.role, req.url, req.req,
                       again=_APPLICATION_AGAIN, overlaid=True)
    if not (key := _application_key(row)):
        raise HTTPException(status_code=400, detail="This role has no link to a posting.")
    return row, key


def _application_key(row: dict) -> str:
    job = job_for_row(row)
    return kit_files.kit_key(job.url, job.role) if job else ""


def _application_task(key: str) -> dict | None:
    """What this board is doing with an application now: {"id", "doing"}."""
    return next(({"id": task_id, "doing": doing} for doing in _APPLICATION_DOING
                 if (task_id := _tasks.pending_for(_APPLICATION, f"{key} {doing}"))), None)


def _claim_application(key: str, doing: str) -> tuple[str, bool]:
    """(task id, whether this call started it), as _claim_task: the same thing
    asked for twice is one task, and another thing meanwhile is refused. Only
    `start` spends, so only it needs the work slot."""
    global _work_running
    with _add_job_lock:
        if running := _application_task(key):
            if running["doing"] == doing:
                return running["id"], False
            raise HTTPException(status_code=409, detail=_APPLICATION_DOING[running["doing"]])
        if doing == "start":
            _refuse_while_working()
        task_id = _tasks.create(_APPLICATION, f"{key} {doing}")
        if doing == "start":
            _work_running = (_APPLICATION, task_id)
    return task_id, True


def _run_application(task_id: str, work, after=None) -> None:
    """`after` runs once the task has its outcome, so nobody waits for it."""
    outcome: tuple[str, object] = ("error", _APPLICATION_CRASHED)
    try:
        outcome = ("done", {"state": work()["state"]})
    except applications.Refused as exc:
        outcome = ("error", str(exc))
    except Exception as exc:
        print(f"[application] failed ({type(exc).__name__})")
    finally:
        _end_task(task_id, outcome)
        if after:
            after()


def _application_change(req, change) -> JSONResponse:
    """Make one change to this row's application as it is on the disk now, and
    answer the card as it then stands. `change(career_ops, job, app)`."""
    row, key = _application_row(req)
    if running := _application_task(key):
        raise HTTPException(status_code=409, detail=_APPLICATION_DOING[running["doing"]])
    co = _career_ops_local()
    try:
        with applications.changing:
            change(co, job_for_row(row), _own_application(co, row))
        return _application_json(co, row, key)
    except applications.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


def _own_application(co: Path, row: dict) -> dict:
    app = application_card.of_row(co, row)
    if app is None or not apply_form.is_for(app, row):
        raise applications.Refused("This role has no application here yet.")
    return app


def _application_json(co: Path, row: dict, key: str) -> JSONResponse:
    task = _application_task(key)
    card = application_card.card(co, row, busy=task is not None)
    if card.get("url"):
        _cards_opened[applications.id_of(card["url"])] = applications._now()
    # Never cached: every answer the person gave, on what may be a shared phone.
    return JSONResponse({**card, "task": task}, headers={"Cache-Control": "no-store"})


def _refuse_without_forms(co: Path, owner: bool) -> None:
    blocker = features.first_blocker(features.application_gaps(co, hosted=owner, root=ROOT))
    if blocker:
        raise HTTPException(status_code=_GAP_STATUS.get(blocker.code, 503), detail=blocker.message)


@app.get("/api/application/{num}")
def application_view(num: str, company: str | None = None, role: str | None = None,
                     url: str | None = None, req: str | None = None) -> JSONResponse:
    """One row's application as it stands (application_card.card), and what this
    board is doing with it (`task`), so a page reloaded meanwhile finds it."""
    row, key = _application_row(ApplicationRequest(num=num, company=company, role=role, url=url, req=req))
    try:
        return _application_json(_career_ops_local(), row, key)
    except applications.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.get("/api/application/file/{ref}/{kind}")
def application_file(ref: str, kind: str, v: str = "") -> Response:
    """A picture of a form, or a file that went with it, by the link the card
    gave: 404 once it is not the one the link was made for. Pictures are shown
    in the page, files are downloads."""
    found = application_card.file(ref, kind, v)
    if found is None:
        raise HTTPException(status_code=404, detail="That file has changed since. Open the application again.")
    content, media_type, name = found
    shown = "inline" if kind in application_card.PICTURES else "attachment"
    return Response(content, media_type=media_type, headers={
        "Cache-Control": "no-store",
        "Content-Disposition": f"{shown}; filename*=utf-8''{urllib.parse.quote(name)}"})


@app.post("/api/application/start")
def application_start(req: ApplicationStartRequest, request: Request) -> JSONResponse:
    """Read this role's form, bring its kit up to date and fill the form in, as
    far as it goes without the person. Nothing is sent. Answers {"task_id"}."""
    owner = _caller_kind(request) == "owner"
    row, key = _application_row(req)
    _refuse_never_apply(row)
    co = _career_ops_local()
    _refuse_without_forms(co, owner)
    blocker = features.first_blocker(features.kit_gaps(co, hosted=owner))
    if blocker and apply_kit.would_spend(co, row):
        raise HTTPException(status_code=_GAP_STATUS.get(blocker.code, 503), detail=blocker.message)
    task_id, started = _claim_application(key, "start")
    if started:
        def spent(provider: str, model: str, calls: int) -> None:
            _spend(_APPLICATION, provider, model, calls, owner=owner)

        _start_worker(task_id, _run_application, task_id, lambda: apply_form.prepare(
            co, row, owner=owner, wait=_APPLICATION_TURN, again=req.again, spend=spent,
            on_step=lambda label: _tasks.step(task_id, label)))
    return JSONResponse({"task_id": task_id})


@app.post("/api/application/answer")
def application_answer(req: ApplicationAnswerRequest) -> JSONResponse:
    """The person's own answer to one question, or their yes to a draft. No AI."""
    def change(co, job, app) -> None:
        item = next((i for i in apply_form.sort_out(co, job, app)
                     if (i["id"], i["label"]) == (req.id, req.question)), None) if app.get("form") else None
        if item is None:
            raise applications.Refused("The form has changed since this page loaded. Open the application again.")
        apply_form.answer(co, job, app, item, req.answer)
    return _application_change(req, change)


@app.post("/api/application/agree")
def application_agree(req: ApplicationAgreeRequest) -> JSONResponse:
    """The person's yes to one line that sending the form has them agree to, or
    to one reason to look twice. One line, one yes."""
    return _application_change(req, lambda co, job, app: apply_form.agree(app, req.text))


@app.post("/api/application/self-id")
def application_self_id(req: ApplicationSelfIdRequest) -> JSONResponse:
    """The person's own choice to have self-identification filled in: kept on
    this server for every form that asks the same, never shown to an AI."""
    def change(co, job, app) -> None:
        if not app.get("form"):
            raise applications.Refused("This form hasn't been read yet.")
        apply_form.keep_self_id(app, apply_form.sort_out(co, job, app), req.answers)
    return _application_change(req, change)


@app.post("/api/application/withdraw")
def application_withdraw(req: ApplicationRequest) -> JSONResponse:
    """Take back an approval that hasn't been sent, one waiting its turn or
    already in the browser included: the last step checks for it. And keep the
    application for the person: Auto never sends it, only their own Approve."""
    row, key = _application_row(req)
    co = _career_ops_local()
    try:
        with applications.changing:
            applications.keep_back(_own_application(co, row))
        return _application_json(co, row, key)
    except applications.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


def _application_worker(req, request: Request, doing: str, work, before=None, after=None) -> JSONResponse:
    owner = _caller_kind(request) == "owner"
    row, key = _application_row(req)
    co = _career_ops_local()
    _refuse_without_forms(co, owner)
    task_id, started = _claim_application(key, doing)
    if started:
        try:
            with applications.changing:
                app = _own_application(co, row)
                if before:
                    before(app)
        except BaseException as exc:
            _tasks.discard(task_id)
            if isinstance(exc, applications.Refused):
                raise HTTPException(status_code=409, detail=str(exc)) from None
            raise
        _start_worker(task_id, _run_application, task_id, lambda: work(co, app, task_id), after and (lambda: after(co, app["id"])))
    return JSONResponse({"task_id": task_id})


@app.post("/api/application/fill")
def application_fill(req: ApplicationRequest, request: Request) -> JSONResponse:
    """Fill the form in with the answers there are now. Nothing is sent."""
    return _application_worker(req, request, "fill",
                               lambda co, app, _: apply_form.fill_in(co, {**app, "touched": True}, wait=_APPLICATION_TURN))


@app.post("/api/application/send")
def application_send(req: ApplicationSendRequest, request: Request) -> JSONResponse:
    """Approve exactly what the page showed, and send it, once. Claimed before it
    is approved, so a second tap watches the first and can't disturb it. One that
    doesn't end as it should is said by a message too: the page may be closed."""
    return _application_worker(req, request, "send",
                               lambda co, app, task_id: apply_form.send(
                                   co, app["id"], wait=_APPLICATION_TURN, code=lambda app: _their_code(task_id, app)),
                               before=lambda app: applications.approve(app, req.shown), after=notices.after_sending)


def _their_code(task_id: str, app: dict) -> str:
    """The code the employer's site emailed the person, once they enter it. The page
    reads the card again at each step, and the message is for when it is closed."""
    _tasks.step(task_id, "Waiting for the code from your email")
    if not app["code"]["wrong"]:
        threading.Thread(target=notices.code_wanted, args=(dict(app),), daemon=True).start()
    if said := apply_form.code_from_board(app):
        _tasks.step(task_id, "Sending it with the code")
    return said


@app.post("/api/application/code")
def application_code(req: ApplicationCodeRequest) -> JSONResponse:
    """The code from the person's email, for the form that is held open for it, or blank
    to give that up and finish it by hand. It is never stored, and nothing here reads
    their email: the employer's site asks for it to know that a person is there."""
    row, key = _application_row(req)
    co = _career_ops_local()
    try:
        apply_form.enter_code(_own_application(co, row), req.code)
        return _application_json(co, row, key)
    except applications.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.post("/api/application/stop")
def application_stop(req: ApplicationStopRequest) -> JSONResponse:
    """The switch: while it is on nothing is filled in or sent, and what was
    approved and hasn't gone needs a new yes. `on_its_way` says that one had
    already gone to the employer's site, which nothing can call back."""
    try:
        on_its_way = applications.stop() if req.stopped else applications.resume()
    except applications.Refused as exc:          # Auto's settings can't be read
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return JSONResponse({"stopped": applications.stopped(), "on_its_way": bool(on_its_way)})


@app.get("/api/usual-answers")
def usual_answers_page() -> JSONResponse:
    """The questions form after form asks, with the person's answers
    (pipeline/usual_answers.py), and what they say of themselves, which only
    apply_form reads. Never cached, as an application isn't."""
    try:
        return JSONResponse({"facts": usual_answers.page(_career_ops_local()), "about": apply_form.about_you()},
                            headers={"Cache-Control": "no-store"})
    except applications.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.post("/api/usual-answers")
def usual_answers_save(req: UsualAnswerRequest) -> JSONResponse:
    """Keep or forget one of them. No AI, and nothing about it in the log."""
    try:
        if req.fact == "about":
            apply_form.save_about_you({name: str(value) for name, value in (req.value or {}).items()})
        else:
            usual_answers.save(_career_ops_local(), req.fact, req.value)
    except applications.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return usual_answers_page()


# ── Auto ─────────────────────────────────────────────────────────────────────
# What goes without a tap is sent from here: the board runs all day, has the form
# filler, and is where a code from the person's email is entered. One thread looks
# about every minute for as long as the server runs, and sends at most one each time,
# in that same thread. pipeline/auto_apply.py decides which and when, and is asked
# again as the form is about to go. Nothing here logs a name.

_AUTO_EVERY = 60                                 # seconds
_AUTO_BUSY = "Another application is being filled in or sent. It looks again in a minute."
_auto_look = {"at": "", "wrong": ""}             # when it last looked, and what kept it from sending
_auto_settled = False                            # what an earlier server left behind has been put right
_cards_opened: dict[str, datetime.datetime] = {} # by application: when its card was last read


def _settle_applications(co: Path) -> None:
    """Once after a start, whether Auto is on or off: say how a send ended that was cut
    off, and take back a yes nobody is acting on any more. The person is told, as they
    are of one that ends while the board runs."""
    global _auto_settled
    before = {app["id"]: app["state"] for app in application_card.records()}
    if before:
        try:
            applications.settle(by=applications.BY_AUTO)     # only this loop gives and acts on Auto's yes, and it has just started
        finally:                                 # one that can't be read doesn't keep the rest from being said
            for app in application_card.records():
                if app["state"] != before.get(app["id"], app["state"]):
                    notices.after_sending(co, app["id"])
    _auto_settled = True


def _send_one(co: Path) -> str:
    """Send the application that goes by itself now, if there is one. What kept it from
    looking or from sending, or "": how a send ended is on its record."""
    if not _auto_settled:
        _settle_applications(co)
    settings = applications.auto()
    if not settings["on"] or applications.stopped():
        return ""

    def missing(**how) -> str:
        blocker = features.first_blocker(features.application_gaps(co, hosted=hosted.owner_mode(), root=ROOT, **how))
        return blocker.message if blocker else ""
    if why := missing():
        return why
    if _tasks.running(_APPLICATION) or applications.held_elsewhere():
        return _AUTO_BUSY
    said = auto_apply.say_holds(co, settings)

    def opened() -> set[str]:
        since = applications._now() - auto_apply.LOOKING
        return {app_id for app_id, at in list(_cards_opened.items()) if at > since}
    app, wrong = auto_apply.next_one(co, settings, skip=opened())
    if app is None:
        return said or (f"One application couldn't be looked at ({wrong})." if wrong else "")
    if why := missing(ask=True):                 # before the yes: one that comes to nothing counts against it
        return why
    if app["id"] in opened():                    # while the form filler was asked
        return ""
    task_id, started = _claim_application(_application_key(apply_form._on_board(apply_form._rows(co), app)), "send")
    if not started:
        return _AUTO_BUSY
    try:
        auto_apply.say_yes(co, app["id"])
    except BaseException:
        _tasks.discard(task_id)
        raise
    _run_application(task_id, lambda: apply_form.send(co, app["id"], wait=60, code=lambda app: _their_code(task_id, app),
                                                      last_look=auto_apply.refuse),
                     lambda: notices.after_sending(co, app["id"]))
    return ""


def _auto_tick() -> None:
    """One look. Whatever goes wrong, the next one comes, and the panel says what it was."""
    wrong = "Something went wrong as it looked." + applications.or_ask(" The log says what kind of error it was.")
    try:
        wrong = _send_one(_career_ops_local())
    except applications.Refused as exc:
        wrong = _AUTO_BUSY if str(exc) == applications.BUSY else str(exc)
    except HTTPException:                        # they pressed something on its card this very moment
        wrong = _AUTO_BUSY
    except Exception as exc:                     # noqa: BLE001 - its text could name the employer
        print(f"[auto] failed ({type(exc).__name__})")
    _auto_look.update(at=applications._now().isoformat(timespec="seconds"), wrong=wrong)


def _auto_loop(over: threading.Event) -> None:
    while not over.is_set():
        _auto_tick()
        over.wait(_AUTO_EVERY)


def _auto_is_on() -> bool:
    try:
        return applications.auto()["on"]
    except applications.Refused:                 # nothing is sent, and the panel says why
        return False


class AutoRequest(BaseModel):
    changes: dict                                # only the settings that were changed


@app.get("/api/auto")
def auto_page() -> JSONResponse:
    """Auto's settings, what it has sent and what holds it up (auto_apply.page), and what
    of this server matters to it: whether the person can be sent a message, whether
    Applied is passed on to their other copies, what an AI needs before it can write
    (`no_ai`), and how the last look ended."""
    try:
        page = auto_apply.page(_career_ops_local())
    except applications.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    from pipeline import apply_kit
    prepares = None                              # not known: what can't be read is said already
    with contextlib.suppress(applications.Refused):
        prepares = apply_form.prepares()
    resume = bool(apply_kit._resume_on_file(ROOT, hosted=hosted.owner_mode()))
    gap = features.first_blocker(features.kit_gaps(_career_ops_local(), hosted=hosted.owner_mode()))
    return JSONResponse({**page, "no_ai": gap.message if gap else "", "prepares": prepares, "resume": resume, "messages": notices.set_up(),
                         "pushes": _sends_on_refresh(), "look": _auto_look},
                        headers={"Cache-Control": "no-store"})


@app.post("/api/auto")
def auto_save(req: AutoRequest) -> JSONResponse:
    """Keep the settings the person changed (applications.set_auto), all of them or none."""
    try:
        applications.set_auto(req.changes)
    except applications.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return auto_page()


# ── How much is kept ready ───────────────────────────────────────────────────

class ReadyRequest(BaseModel):
    changes: dict                                # only the settings that were changed


@app.get("/api/ready")
def ready_page() -> JSONResponse:
    """How many roles the daily run keeps ready, from which score, and how many at one
    employer (packets.settings; null is no limit); `lowest`, the score nothing is written
    below; `places`, how many filled-in forms may wait where the search settings say; and
    `forms`, how many may as things stand."""
    from pipeline import apply_kit
    places = None
    with contextlib.suppress(applications.Refused):      # the form filler says what is wrong with them
        places = apply_form.read_rules().places
    return JSONResponse({**packets.settings(), "lowest": apply_kit.tailor_line(), "places": places, "forms": packets.forms(places)},
                        headers={"Cache-Control": "no-store"})


@app.post("/api/ready")
def ready_save(req: ReadyRequest) -> JSONResponse:
    """Keep the settings the person changed (packets.set_settings), all of them or none."""
    try:
        packets.set_settings(req.changes)
    except applications.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return ready_page()


# ── Interview prep ───────────────────────────────────────────────────────────
# One role's interview notes, written on this server with the board's own AI
# key and no web research (skills.interview_prep_markdown says what goes in
# and what code writes around the model's text), for the local page and a
# hosted board's owner. The owner-route recipe again: a fixed-path POST that
# starts it and answers its task id at once, the one task poll, and two reads
# by the row's number and identity — the prep as it stands, rendered inert,
# and its file. Both reads are the owner's and the machine's only
# (_PREP_READS): a prep holds the person's stories, pay target and notes about
# the interview. The launchpad's /api/skills/run and /api/skills/launch stay
# the machine's: their prep is a CLI agent's, with web research, on this
# server's terminal.

_PREP = "prep"
_PREP_SKILL = "interview-prep"
_PREP_AGAIN = "open the interview prep again"
_PREP_NO_REPORT = ("There's no evaluation report for this role on the board yet, so there's "
                   "nothing to prepare from.")
_PREP_NOTES_TOO_LONG = (f"Your notes are longer than {skills.PREP_NOTES_MAX:,} characters — "
                        "shorten them and try again.")
_PREP_NONE = "There's no interview prep for this role yet."
_PREP_OTHER_OPENING = ("The interview prep saved for this title was written for another opening "
                       "with the same title (evaluation #{num}) — Prepare again to replace it "
                       "with one for this role.")
_OWNER_PREP_FAILED = ("The AI couldn't finish your interview prep, so nothing was saved — try "
                      "again in a few minutes, and if it keeps happening, ask whoever runs this "
                      "server.")
_OWNER_PREP_CRASHED = ("Something went wrong while writing your interview prep — try again, "
                       "and if it keeps happening, ask whoever runs this server.")


class SkillStartRequest(BaseModel):
    skill: str
    num: str
    # The row's identity as the board showed it (StatusChange): a tab left open
    # across a Refresh would otherwise prepare, and pay for, a stranger's role.
    company: str | None = None
    role: str | None = None
    url: str | None = None
    req: str | None = None
    # What the person knows about the interview: the invite, who they are
    # meeting, the format. Data for the prompt, never instructions.
    notes: str = ""
    force: bool = False


def _prep_target(num, company, role, url, req) -> tuple[dict, Path | None, list[dict]]:
    """The row a prep request means (_resolve_row: 409 when the board changed
    under the tab), where its prep lives (skills.prep_path, from the row's own
    company, role, report number and posting — never a name from the browser)
    and the tracker's rows it was found among."""
    rows = data.load_jobs(_career_ops())["rows"]
    row = _resolve_row(num, company, role, url, req, rows=rows, again=_PREP_AGAIN)
    return row, skills.prep_path(_career_ops_local(), row.get("company", ""),
                                 row.get("role", ""), row.get("report_num", ""),
                                 row.get("posting_url", "")), rows


def _prep_key(path: Path, row: dict) -> str:
    """The task key of a prep: its file AND the evaluation it is written from,
    since two openings with one title share a file (skills.prep_path). Keyed on
    the file alone, a second opening asking while the first was being prepared
    was handed the first one's task — its notes dropped, and the other posting's
    prep shown as its own; keyed so, it meets the work slot's 409 instead, and
    the slot still lets only one prep write the file at a time."""
    return f"{path.name}#{_report_int(row.get('report_num'))}"


def _other_opening(row: dict, from_report: str, rows: list[dict]) -> bool:
    """Whether a prep of ours written from evaluation `from_report` was written
    for ANOTHER row — one whose current evaluation that is, a second opening
    whose company and title make the same file name — rather than for this row
    before it was evaluated again."""
    n = _report_int(from_report)
    return (n is not None and n != _report_int(row.get("report_num"))
            and any(r is not row and _report_int(r.get("report_num")) == n for r in rows))


def _run_prep(task_id: str, row: dict, report_file: Path, *, notes: str, force: bool,
              owner: bool) -> None:
    """The background prep. The work slot is freed whatever happens
    (_end_task). A failure is a sentence: the prep's own refusals already are,
    and the provider's error — or a crash — is the developer's text, which a
    local user sees and a hosted owner does not (it goes to the log)."""
    def spent(provider: str, model: str, calls: int) -> None:
        _spend(_PREP, provider, model, calls, owner=owner)

    outcome: tuple[str, object] = ("error", _OWNER_PREP_CRASHED)
    try:
        skills.interview_prep_markdown(
            _career_ops_local(), company=row.get("company", ""), role=row.get("role", ""),
            report_num=row.get("report_num", ""), report_file=report_file,
            posting_url=row.get("posting_url", ""), notes=notes, force=force, hosted=owner,
            on_step=lambda label: _tasks.step(task_id, label), spend=spent)
        outcome = ("done", {"report_num": row.get("report_num", "")})
    except skills.PrepCallFailed as exc:
        cause = exc.__cause__
        print(f"[prep] the AI call failed: {type(cause).__name__}: {cause}")
        outcome = ("error", _OWNER_PREP_FAILED if owner else
                   f"The AI couldn't write the interview prep ({type(cause).__name__}: {cause}).")
    except skills.SkillError as exc:
        outcome = ("error", str(exc))
    except Exception as exc:
        print(f"[prep] failed: {type(exc).__name__}: {exc}")
        if not owner:
            outcome = ("error",
                       f"The interview prep could not be written ({type(exc).__name__}: {exc}).")
    finally:
        _end_task(task_id, outcome)


@app.post("/api/skills/start")
def skill_start(req: SkillStartRequest, request: Request) -> JSONResponse:
    """Start writing one role's interview prep; answers {"task_id"} at once,
    and the page polls /api/tasks/{task_id}. Everything that can refuse does so
    first, before anything is spent: the skill (404: interview-prep is the one
    this route runs), the row as the board showed it (409), notes over
    PREP_NOTES_MAX (400), the evaluation report it is written from (409, or
    the sentence saying the cloud's report has not reached this board yet),
    readiness (features.interview_prep_gaps, the sentence the page shows), a
    prep already there (409: never one an agent wrote, one of ours only with
    `force`), the work slot (409). The same role already preparing answers
    that task's id."""
    if req.skill != _PREP_SKILL:
        raise HTTPException(status_code=404, detail=f"Unknown skill {req.skill!r}.")
    owner = _caller_kind(request) == "owner"
    row, path, rows = _prep_target(req.num, req.company, req.role, req.url, req.req)
    if len(req.notes) > skills.PREP_NOTES_MAX:
        raise HTTPException(status_code=400, detail=_PREP_NOTES_TOO_LONG)
    co = _career_ops_local()
    report_num = row.get("report_num", "")
    report_file = data.find_report_file(co / "reports", report_num) if report_num else None
    if report_file is None or path is None:
        cloud = bool(report_num) and state_sync.cloud_links_report(report_num)
        raise HTTPException(status_code=409, detail=(state_sync.REPORT_NOT_HERE_YET if cloud
                                                     else _PREP_NO_REPORT))
    blocker = features.first_blocker(features.interview_prep_gaps(co, hosted=owner))
    if blocker:
        raise HTTPException(status_code=_GAP_STATUS.get(blocker.code, 503),
                            detail=blocker.message)
    key = _prep_key(path, row)
    if (running := _tasks.pending_for(_PREP, key)) is not None:
        return JSONResponse({"task_id": running})
    if refusal := skills.prep_refusal(path, force=req.force, hosted=owner):
        if refusal == skills.PREP_EXISTS:
            written_from = skills.prep_report_num(skills.read_prep(path) or "")
            if _other_opening(row, written_from, rows):
                refusal = _PREP_OTHER_OPENING.format(num=written_from)
        raise HTTPException(status_code=409, detail=refusal)
    task_id, started = _claim_task(_PREP, key)
    if started:
        _start_worker(task_id, _run_prep, task_id, row, report_file, notes=req.notes,
                      force=req.force, owner=owner)
    return JSONResponse({"task_id": task_id})


@app.get("/api/skills/prep/{num}")
def prep_view(num: str, company: str | None = None, role: str | None = None,
              url: str | None = None, req: str | None = None) -> JSONResponse:
    """One row's interview prep as it stands: whether there is one, the date
    it was prepared, the report it was written from beside the row's current
    one — `other_opening` when that is another row's current evaluation (two
    openings with one title share a file), else `stale` when it differs from
    this row's (evaluated again since) — whether this server wrote it (`ours`:
    one it did not, an agent's with web research or the person's, is shown and
    never replaced), the prep rendered inert (data.render_markdown_html, as a
    report is), and the id of a prep still being written for it (`building`,
    so a page reloaded mid-prep finds it again). The row by its number and the
    identity the board showed (409 when they no longer name one row). Never
    cached: it holds the person's stories and pay target."""
    row, path, rows = _prep_target(num, company, role, url, req)
    current = row.get("report_num", "")
    body: dict = {"exists": False, "ours": False, "prepared_at": "", "from_report": "",
                  "current_report": current, "stale": False, "other_opening": False,
                  "html": "",
                  "building": _tasks.pending_for(_PREP, _prep_key(path, row)) if path else None}
    if path is not None and path.is_file():
        # Unreadable (not UTF-8) is still a prep, and not ours: it is offered
        # as its file, and never written over.
        text = skills.read_prep(path)
        ours = skills.prep_is_ours(text)
        from_report = skills.prep_report_num(text) if ours else ""
        prepared = (skills.prep_prepared_on(text) if ours else "") or \
            datetime.date.fromtimestamp(path.stat().st_mtime).isoformat()
        other = _other_opening(row, from_report, rows)
        # Its lists widened to Python-Markdown's four-space nesting first: a
        # prep's questions carry their answers as lists nested the CommonMark
        # way, which renders flat, each answer read as another question.
        body.update(exists=True, ours=ours, prepared_at=prepared, from_report=from_report,
                    other_opening=other,
                    stale=bool(not other and from_report and current
                               and _report_int(from_report) != _report_int(current)),
                    html=(data.render_markdown_html(data.widen_list_nesting(text))
                          if text is not None else ""))
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@app.get("/api/skills/prep/{num}/file")
def prep_file(num: str, company: str | None = None, role: str | None = None,
              url: str | None = None, req: str | None = None) -> FileResponse:
    """One row's interview prep as its markdown file, by the row's number and
    identity — the server derives the path and the name it is saved under,
    never the browser. Sent as an attachment and never cached."""
    _, path, _ = _prep_target(num, company, role, url, req)
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail=_PREP_NONE)
    return FileResponse(str(path), media_type="text/markdown; charset=utf-8",
                        filename=path.name, headers={"Cache-Control": "no-store"})


# ── browser-agent handoff ────────────────────────────────────────────────────
# The UI never launches a browser agent (none expose a programmatic session
# API) — it builds the work-order + paste-ready prompts the user hands to
# whichever agent they use. Batch = the old "Batch apply" slot; per-role = a
# prompt from the report pane.

# The one build slot: {"id", "status": running|done|failed, "result"?, "error"?}.
# A singleton (not a task registry like add-job) because builds are
# single-flight by design — a new build simply replaces the finished one.
_handoff_task: dict | None = None
_handoff_lock = threading.Lock()
# The build runs in-process (so tests can monkeypatch handoff.run and the result
# stays a plain function return), so to stream its progress to the UI the way the
# local pipeline run does we redirect its stdout to this file and tail it on each
# status poll. Single-flight (one build at a time), so a fixed path — truncated
# per build — is enough; no per-job filenames needed.
_HANDOFF_LOG = ROOT / ".ui-cache" / "handoff-build.log"


class HandoffBuildRequest(BaseModel):
    board: str = "both"
    limit: int | None = None
    tailor: bool = False


def _handoff_running() -> bool:
    with _handoff_lock:
        return bool(_handoff_task and _handoff_task.get("status") == "running")


def _finish_handoff(job_id: str, **fields) -> None:
    global _handoff_task
    with _handoff_lock:
        if _handoff_task and _handoff_task.get("id") == job_id:
            _handoff_task = {"id": job_id, **fields}


def _run_handoff_build(job_id: str, board: str, limit: int | None, tailor: bool) -> None:
    try:
        # Capture the build's [handoff] progress to a file so the status poll can
        # stream it to the UI. Line-buffered (buffering=1) so each printed line is
        # flushed to disk immediately and the tail updates live; sys.stdout is
        # restored on exit. Caveat: redirect_stdout/stderr are process-global, so
        # a concurrent background thread that prints during a long (--tailor) build
        # — a recheck sweep, onboarding — has its output diverted here too (and
        # away from the console). Accepted for a localhost single-user UI: at worst
        # a stray line lands in this log; the build result itself is unaffected.
        _HANDOFF_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(_HANDOFF_LOG, "w", encoding="utf-8", errors="replace", buffering=1) as log, \
                contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            # Pass the server's ROOT-anchored career-ops so a RELATIVE
            # CAREER_OPS_PATH resolves the same tree the UI reads from — handoff's
            # own default only anchors an absolute value (review L2).
            rc = handoff.run(board=board, limit=limit, tailor=tailor,
                             career_ops=_career_ops_local())
        if rc != 0:
            _finish_handoff(job_id, status="failed",
                            error="handoff exited non-zero — no scored roles found "
                                  "(run an evaluation first, or point --queue at a scored export)")
            return
        # One session per site: hand back a paste-ready kickoff prompt for each
        # non-empty per-site work-order run() just wrote (session_summaries owns
        # the filename→session mapping; a site emptied this run is skipped).
        sessions = handoff.session_summaries(handoff.default_out_dir(),
                                             career_ops=_career_ops_local())
        _finish_handoff(job_id, status="done", result={
            "sessions": sessions,
            "total_fresh": sum(s["fresh"] for s in sessions),
            # Rows re-emitted ready-to-submit — forms waiting on the person's
            # click, not on the agent — counted apart from the fresh ones.
            "total_ready": sum(s["ready"] for s in sessions),
        })
    except Exception as exc:  # surface, never wedge the slot in "running"
        _finish_handoff(job_id, status="failed", error=str(exc))


@app.post("/api/handoff/build")
def handoff_build(req: HandoffBuildRequest) -> JSONResponse:
    """Build the work-order in the background (tailoring can take minutes).
    Single-flight: one build at a time, and never while a local pipeline run
    is rewriting the tracker under us (run_local refuses the reverse too), nor
    beside a Refresh or a Push (which refuse the reverse too)."""
    global _handoff_task
    # `board` is an unconstrained str on the wire; reject an unknown one before it
    # reaches handoff.run() (where a narrowed build would write a stray empty
    # next-roles-<garbage>.jsonl). "both" = a session per site.
    if req.board != "both" and req.board not in handoff.KNOWN_BOARDS:
        raise HTTPException(status_code=400, detail=f"Unknown board '{req.board}'.")
    _refuse_during_local_run()
    _refuse_during_sync()
    with _handoff_lock:
        if _handoff_task and _handoff_task.get("status") == "running":
            raise HTTPException(status_code=409,
                                detail="A work-order build is already in progress.")
        previous = _handoff_task
        # Clear the previous build's log BEFORE publishing this task (and while
        # holding the lock the status poll also takes) so a poll for this build
        # can't return the prior build's tail in the window before the worker
        # thread truncates the file. Truncate before the status flip so a failure
        # here surfaces as an error without wedging the slot in "running".
        _HANDOFF_LOG.parent.mkdir(parents=True, exist_ok=True)
        _HANDOFF_LOG.write_text("", encoding="utf-8")
        job_id = str(uuid.uuid4())
        _handoff_task = {"id": job_id, "status": "running"}
    # Asked again now that the build is published, which is what a Refresh or
    # a Push asks about once it has counted itself (_no_other_tracker_writer):
    # set, then check, from both sides, so a sync that began since the check
    # above cannot run beside this build. The two locks are never nested.
    try:
        _refuse_during_sync()
    except HTTPException:
        with _handoff_lock:
            if _handoff_task and _handoff_task.get("id") == job_id:
                _handoff_task = previous
        raise
    threading.Thread(target=_run_handoff_build,
                     args=(job_id, req.board, req.limit, req.tailor),
                     daemon=True).start()
    return JSONResponse({"job_id": job_id})


@app.get("/api/handoff/build-status/{job_id}")
def handoff_build_status(job_id: str) -> JSONResponse:
    with _handoff_lock:
        task = dict(_handoff_task) if _handoff_task and _handoff_task.get("id") == job_id else None
    if task is None:
        raise HTTPException(status_code=404, detail="Unknown build task")
    task.pop("id", None)
    # The captured build log — live while running, retained on the terminal state
    # — so the 🤝 panel can stream progress like the local pipeline run does.
    task["log_tail"] = tail_text(_HANDOFF_LOG, 40)
    return JSONResponse(task)


@app.get("/api/handoff/role-prompt/{num}")
def handoff_role_prompt(num: str, request: Request, company: str | None = None,
                        role: str | None = None, url: str | None = None,
                        req: str | None = None) -> JSONResponse:
    """A paste-ready, agent-agnostic prompt for handing off ONE tracker role to
    the user's browser agent. This route gathers the UI-layer facts (row,
    report, this posting's tailored résumé and cover letter from its apply kit);
    handoff.role_prompt renders them so the writeback contract lives beside its
    parser. The row by number, checked against the identity the board showed
    when the page sends it (_resolve_row)."""
    if any(v is not None for v in (company, role, url, req)):
        row = _resolve_row(num, company, role, url, req, again="hand it off again")
    else:
        row = _find_role(num)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No triaged role #{num}.")
    url = data.extract_url(row.get("notes", ""))
    if not url:
        raise HTTPException(
            status_code=400,
            detail="This role has no posting URL in its tracker notes — nothing to hand off.",
        )
    _refuse_never_apply(row)
    company = row.get("company", "")
    career_ops = _career_ops_local()
    found_at = ""
    if why := handoff.by_hand(url):
        if handoff.board_of(url) not in handoff.BY_HAND_BOARDS:
            raise HTTPException(status_code=409, detail=why)
        # The employer's own posting, when a kit or a work-order build has found it.
        found_at, url = url, apply_mode.agent_link(career_ops, job_for_row(row), never_apply.listed())
        if not url or handoff.by_hand(url):
            raise HTTPException(status_code=409, detail=f"{why} {handoff.NO_EMPLOYER_LINK}")
    if why := handoff.already_given(career_ops, handoff.default_out_dir(), row, url, found_at=found_at):
        raise HTTPException(status_code=409, detail=why)
    # Number-based lookup (not the link target) — tolerant of report renames,
    # same convention as the skills launchpad.
    report = data.find_report_file(career_ops / "reports", row.get("report_num", ""))
    # profile defaults to the handoff dir's living PROFILE.md (the fact bank +
    # standing answers the agent tailors from) — not the raw onboarding YAML.
    # The files the prompt names are brought up to date first, as a handoff
    # build does: PROFILE.md, which the agent reads directly, so a blank one
    # setup left (#283) is replaced; and below, a Markdown résumé's upload PDF.
    # Only for the person at this machine: this is a GET, and from the LAN the
    # UI changes nothing but the board (_LAN_MUTABLE).
    local = not _lan_enabled() or _peer_is_local_admin(request)
    if local:
        try:
            handoff.bootstrap_handoff_dir(handoff.default_out_dir(), career_ops=career_ops)
        except OSError as e:
            print(f"[handoff] could not prepare the handoff folder ({e})")
    # This posting's own files, current for this role (apply_kit.current_files):
    # by company it named a résumé tailored for another role at the company.
    kit = apply_kit.current_files(career_ops, row)
    resume = kit["resume"]
    if resume is None and local:
        # The prompt then names the copy's default upload: bring a Markdown
        # résumé's PDF up to date first, as a handoff build does (a plain def
        # route, so this runs in the threadpool, not on the event loop) — but
        # not again, per click, for content that has already failed to render.
        from pipeline import resume_markdown
        from pipeline.resume_text import resolve_resume_path
        if warning := resume_markdown.ensure_base_pdf(
                ROOT, resolve_resume_path(os.environ.get("RESUME_PATH", ""), ROOT), retry=False):
            print(f"[handoff] {warning}")
    prompt = handoff.role_prompt(
        company, row.get("role", ""), url,
        area=str(row.get("area") or "").strip(),
        report=report,
        resume=resume,
        cover=kit["cover"],
        found_at=found_at,
        career_ops=career_ops,
    )
    return JSONResponse({"company": company, "role": row.get("role", ""), "prompt": prompt})


class _NoCacheStaticFiles(StaticFiles):
    """Serve SPA assets with Cache-Control: no-cache so the browser revalidates
    every load (conditional GET -> 304 when unchanged). Without this a cached
    app.js / onboard.js lingers after a UI change until a manual hard refresh."""
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


# Mount the SPA last so /api/* routes take precedence. html=True serves
# index.html at "/" and for unknown paths (client-side routing friendly).
if STATIC_DIR.exists():
    app.mount("/", _NoCacheStaticFiles(directory=str(STATIC_DIR), html=True), name="static")
