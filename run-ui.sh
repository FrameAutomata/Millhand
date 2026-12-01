#!/usr/bin/env bash
# Launch the local triage UI (macOS / Linux, and Windows from Git Bash).
#   ./run-ui.sh                       # serve on :8000, read ./career-ops
#   ./run-ui.sh --data path/to/dir    # read a different dir (e.g. an extracted artifact)
#   ./run-ui.sh --port 8123
#   ./run-ui.sh --lan                 # also serve to your home network (needs UI_PASSWORD)
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

port=8000
data=""
lan=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --port) port="$2"; shift 2 ;;
    --data) data="$2"; shift 2 ;;
    --lan) lan="1"; shift ;;
    *) echo "unknown arg: $1"; exit 1 ;;
  esac
done

# The venv's interpreter: bin/python, except on Windows, where a venv keeps it
# in Scripts\python.exe. Asked by file rather than by OS, so it is the venv
# setup.sh actually made.
py="$root/.venv/bin/python"
[ -x "$py" ] || py="$root/.venv/Scripts/python.exe"
# UTF-8 for Python's stdio. Under mintty, Git Bash's terminal, a native Windows
# Python sees a pipe rather than a console and encodes what it prints in the
# ANSI code page (cp1252), strictly: a job title with an emoji or a CJK company
# name raises UnicodeEncodeError and stops the stage. Elsewhere UTF-8 is
# already the default, so this changes nothing there; a value the person set
# is kept.
export PYTHONIOENCODING="${PYTHONIOENCODING:-utf-8}"
if ! "$py" -c "import uvicorn, fastapi, markdown" 2>/dev/null; then
  echo "UI dependencies missing. Installing requirements-ui.txt..."
  "$py" -m pip install -r "$root/requirements-ui.txt"
fi

[[ -n "$data" ]] && export CAREER_OPS_PATH="$data"

# LAN mode binds every interface, so anyone on the network can reach the port.
# A password is therefore not optional, and refusing here — before uvicorn ever
# binds — is the only refusal the user sees as a shell error. The server refuses
# again at import for the same reason from the other side: this script cannot
# read .env, and the server can, so a UI_PASSWORD that lives only in .env
# satisfies the server's check and not this one. Export it (or put it in .env
# and export UI_PASSWORD= from the same value) before using --lan.
host_args=()
if [[ -n "$lan" ]]; then
  if [[ -z "${UI_PASSWORD:-}" ]]; then
    echo "--lan needs UI_PASSWORD: this puts the UI on every interface of this" >&2
    echo "machine, so it refuses to start without one. Try:" >&2
    echo "  UI_PASSWORD='something long' ./run-ui.sh --lan" >&2
    exit 1
  fi
  export UI_LAN=1
  # Git Bash rewrites an environment value that looks like a POSIX path on its
  # way to a native program, so a password starting with "/" would reach the
  # server as "C:/Program Files/Git/..." and no login would ever match, while
  # the check above, which sees the shell's value, passes. MSYS2_ENV_CONV_EXCL
  # names what to leave alone; outside Git Bash nothing reads it.
  export MSYS2_ENV_CONV_EXCL="UI_PASSWORD${MSYS2_ENV_CONV_EXCL:+;$MSYS2_ENV_CONV_EXCL}"
  # This launcher is someone sitting at the machine, so a loopback peer here IS
  # the admin. A hosted instance behind a proxy does not set this and therefore
  # cannot have its loopback-only routes reached through the proxy.
  export UI_TRUST_LOOPBACK_PEER=1
  host_args=(--host 0.0.0.0)
  echo "==> LAN mode: sign in with any username and UI_PASSWORD. Basic auth over"
  echo "    plain HTTP is for a network you trust — stop the server before joining"
  echo "    another one. From the LAN this UI can move a card, push it and refresh."
fi

echo "==> Triage UI on http://localhost:$port  (reading: ${CAREER_OPS_PATH:-./career-ops})"
# `${a[@]+"${a[@]}"}` rather than `"${a[@]}"`: under `set -u` an empty array is
# an unbound variable on bash 3.2, which is what macOS still ships.
exec "$py" -m uvicorn pipeline.app.server:app --port "$port" ${host_args[@]+"${host_args[@]}"}
