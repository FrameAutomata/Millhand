#!/usr/bin/env bash
# Millhand setup (macOS / Linux, and Windows from Git Bash).
# Creates Python venv, installs deps, clones career-ops, copies example configs.
#
# Windows runs this same script in Git Bash, the bash that Git for Windows
# installs; there is no PowerShell twin to keep in step with it any more. The
# two places Windows differs are handled here rather than in a second script:
# the Python launcher (`py -3.12`) and the venv layout (Scripts\python.exe
# where everywhere else has bin/python).

set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> Creating Python venv at .venv (Python 3.12 — jobspy pins numpy==1.26.3 which has no 3.13 wheel)"
# Prefer python3.12; then Windows' py launcher, asked for 3.12 and used only if
# it has one (it exits non-zero when 3.12 is not installed; stdin is closed so a
# launcher that would rather offer to install it cannot sit waiting on a prompt
# whose text went to /dev/null); then python3, then python, and hope for the
# best. python3 and python are each asked to run before they are used, because
# on Windows either can be the Microsoft Store stub, which prints "Python was
# not found" and exits: probed, a stub python3 falls through to a real python
# behind it. A stub python is left to fail, since by then it is the only one.
if command -v python3.12 >/dev/null 2>&1; then
  python3.12 -m venv "$root/.venv"
elif command -v py >/dev/null 2>&1 && py -3.12 -c "" </dev/null >/dev/null 2>&1; then
  py -3.12 -m venv "$root/.venv"
elif command -v python3 >/dev/null 2>&1 && python3 -c "" </dev/null >/dev/null 2>&1; then
  python3 -m venv "$root/.venv"
else
  python -m venv "$root/.venv"
fi
# The venv's interpreter: bin/python, except on Windows, where a venv keeps it
# in Scripts\python.exe. Asked by file rather than by OS, so the answer is the
# venv that was actually made. Every Python and pip call below goes through it
# (`-m pip`, not a pip executable: on Windows pip cannot replace its own .exe
# while it runs, so `pip install --upgrade pip` fails where `python -m pip`
# works).
py="$root/.venv/bin/python"
[ -x "$py" ] || py="$root/.venv/Scripts/python.exe"
# UTF-8 for Python's stdio. Under mintty, Git Bash's terminal, a native Windows
# Python sees a pipe rather than a console and encodes what it prints in the
# ANSI code page (cp1252), strictly: a job title with an emoji or a CJK company
# name raises UnicodeEncodeError and stops the stage. Elsewhere UTF-8 is
# already the default, so this changes nothing there; a value the person set
# is kept.
export PYTHONIOENCODING="${PYTHONIOENCODING:-utf-8}"
"$py" -m pip install --upgrade pip
"$py" -m pip install -r "$root/requirements.txt"

echo "==> Installing local UI deps (triage + onboarding app)"
"$py" -m pip install -r "$root/requirements-ui.txt"

echo "==> Cloning career-ops (if missing)"
if [ ! -d "$root/career-ops" ]; then
  git clone --branch main https://github.com/career-ops-hq/career-ops "$root/career-ops"
else
  echo "    career-ops already present, skipping clone"
  # career-ops used to be cloned from a fork, for two features upstream has
  # since merged. A checkout's git state is the person's, so setup never rewrites
  # a remote — it prints the move instead. The bare path, not a URL, so an ssh
  # remote matches too; inside `if`, a failed get-url is just "no". `checkout -b`,
  # not `-B`: a local main of the person's own is refused, loudly, not reset.
  if [ -e "$root/career-ops/.git" ] && \
     git -C "$root/career-ops" remote get-url origin 2>/dev/null | grep -qi 'FrameAutomata/career-ops'; then
    echo "    NOTE: career-ops/ still tracks the retired fork. To move it to upstream main"
    echo "    (cv.md, data/, reports/ and config/profile.yml are untracked and stay put):"
    echo "      git -C career-ops remote set-url origin https://github.com/career-ops-hq/career-ops"
    echo "      git -C career-ops fetch origin --prune"
    echo "      git -C career-ops checkout -b main origin/main"
    echo "      (cd career-ops && npm install --ignore-scripts)"
  fi
fi

echo "==> Installing career-ops node deps"
# --ignore-scripts: career-ops now ships a postinstall that runs
# `npx playwright install chromium --with-deps`. That fights this script on two
# fronts — it downloads a browser before the pin block below has decided which
# version (or whether) we want one, and `--with-deps` shells out to the system
# package manager, which needs root and fails on most dev machines. Under
# `set -euo pipefail` that failure aborts setup outright, before the venv is
# usable. Chromium is installed deliberately further down instead.
(cd "$root/career-ops" && npm install --ignore-scripts)

echo "==> Installing pipeline node deps (yaml, pdf-parse)"
(cd "$root" && npm install)

# PLAYWRIGHT_BROWSERS_PATH means something outside npm already manages the
# browsers — the Nix dev shell (flake.nix) sets it, pointing at the set that
# nixpkgs pins, because the chromium `npx playwright install` downloads is a
# generic-linux build that will not start on NixOS.
#
# Those browsers are keyed to a driver version, while career-ops asks for a
# specific playwright and commits no lockfile — so chromium.launch() fails
# looking for a browser revision that is not there. Pin the npm side to the
# version the browsers actually belong to, and skip the download entirely.
if [ -n "${PLAYWRIGHT_BROWSERS_PATH:-}" ] && [ -n "${PLAYWRIGHT_DRIVER_VERSION:-}" ]; then
  echo "==> Pinning Playwright to $PLAYWRIGHT_DRIVER_VERSION (browsers supplied by PLAYWRIGHT_BROWSERS_PATH)"
  # --no-save, deliberately: career-ops is a checkout the user may pull, and a
  # modified package.json there would conflict.
  #
  # The lockfile has to go first. The npm install above just wrote one naming
  # the resolved version, and npm honours a lock over package.json, so the next
  # install would drag that version back. It is generated, and career-ops does
  # not track it, so dropping it costs nothing.
  #
  # This pin is no longer self-sustaining. career-ops used to ask for a RANGE
  # ("^1.58.1"), so a pinned version inside it satisfied package.json and a
  # later plain `npm install` was a no-op. It now pins playwright EXACTLY, so
  # any driver version other than that one is a mismatch npm will "repair" —
  # re-run this script after any `npm install` inside career-ops.
  # --ignore-scripts here too: this install runs inside career-ops, so its
  # postinstall would fetch the very Chromium this branch exists to avoid.
  if ! (cd "$root/career-ops" && rm -f package-lock.json && \
        npm install --no-save --no-audit --no-fund --ignore-scripts \
          "playwright@$PLAYWRIGHT_DRIVER_VERSION"); then
    echo "    Playwright pin failed — chromium will likely not launch." >&2
    echo "    See the PLAYWRIGHT_* block in flake.nix." >&2
  fi
else
  echo "==> Installing Playwright Chromium (used by the PDF + apply skills, ~150 MB)"
  # `npx playwright install` is idempotent: it no-ops if Chromium of the same
  # version is already on disk, so re-running setup is cheap.
  if ! (cd "$root/career-ops" && npx --yes playwright install chromium); then
    echo "    Playwright Chromium install failed. Re-run later from career-ops/." >&2
  fi
fi

echo "==> Registering the Playwright MCP server with every installed agent CLI (for the apply skill)"
# The registry in pipeline/agent_cli.py knows each CLI's registration (an
# `mcp add` for Gemini CLI / Qwen Code / Claude Code, a JSON config merge for
# OpenCode), treats a "server already registered" error as the benign re-run
# it is, and prints the free-first install hints itself when nothing is
# installed. It always exits 0 — this script runs under `set -e`, and a missing
# CLI must not abort setup.
( cd "$root" && "$py" -m pipeline.agent_cli --register-mcp-all-installed ) \
  || echo "    Playwright MCP registration skipped" >&2

# Rendered resumes: python-docx comes from requirements.txt, and turning a DOCX
# into a PDF needs LibreOffice — for --handoff-tailor's one-page résumés and for
# the upload PDF rendered from a Markdown resume. The Nix dev
# shell supplies it; on macOS it is usually an app bundle, and on Windows an
# install under Program Files, neither on PATH (both are paths
# resume_tailor.find_soffice also looks in; Git Bash mounts C: at /c).
if ! command -v soffice >/dev/null 2>&1 \
   && [ ! -x /Applications/LibreOffice.app/Contents/MacOS/soffice ] \
   && [ ! -f "/c/Program Files/LibreOffice/program/soffice.exe" ] \
   && [ ! -f "/c/Program Files (x86)/LibreOffice/program/soffice.exe" ]; then
  echo "    Note: LibreOffice not found — --handoff-tailor cannot build per-job resumes,"
  echo "    and a Markdown resume gets no upload PDF. Install LibreOffice to enable both."
fi

echo "==> Copying example configs"
[ -f "$root/.env" ] || cp "$root/.env.example" "$root/.env"
[ -f "$root/config/search.yml" ] || cp "$root/config/search.example.yml" "$root/config/search.yml"
mkdir -p "$root/resumes" "$root/output"

echo "==> Preparing the browser-agent handoff folder (creates it + seeds a README)"
( cd "$root" && "$py" -m pipeline.handoff --bootstrap-dir ) \
  || echo "    handoff bootstrap skipped" >&2

echo ""
echo "==> Setup complete."
echo ""
# One "Next" block, picked by what this machine has (#196). The Setup wizard
# writes GitHub secrets, so it cannot finish without a signed-in gh: sending
# someone without one to it walked them through every step to a 502 at Submit,
# with nothing generated. A local run needs only the profile, which
# setup-profile.mjs writes with no gh at all (and run.sh runs it by itself
# when there is no profile yet). QUICKSTART's Step 2 states the same rule.
if [ -f "$root/career-ops/config/profile.yml" ]; then
  echo "Your profile is already set up (career-ops/config/profile.yml). Next:"
  echo "    ./run.sh --evaluate-batch      run the pipeline (needs an LLM API key in .env)"
  echo "    ./run-ui.sh                    the triage UI, at http://localhost:8000"
  echo ""
  echo "To change your answers, re-run  node setup-profile.mjs  or the UI's 'Setup'"
  echo "wizard. The wizard also writes them to GitHub secrets for cloud runs, which"
  echo "needs the GitHub CLI (https://cli.github.com) signed in with 'gh auth login'."
elif command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  echo "Next — create your profile in the browser:"
  echo "    ./run-ui.sh        then open http://localhost:8000  and click  'Setup'"
  echo ""
  echo "The Setup wizard generates your profile from your resume and writes it to"
  echo "this repo's GitHub secrets, so the pipeline can run in the cloud. Run it from"
  echo "your PRIVATE copy: it refuses to write secrets to a public repo."
  echo ""
  echo "Running locally only? You don't need the wizard:  node setup-profile.mjs"
else
  echo "Next — create your profile:"
  echo "    node setup-profile.mjs"
  echo ""
  echo "That is everything a local run needs (./run.sh also runs it for you the"
  echo "first time, if there is no profile yet)."
  echo ""
  echo "To schedule runs in the cloud instead, install the GitHub CLI"
  echo "(https://cli.github.com), run 'gh auth login', then use the browser wizard:"
  echo "    ./run-ui.sh  ->  http://localhost:8000  ->  'Setup'"
fi
