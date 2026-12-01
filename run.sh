#!/usr/bin/env bash
# --batch            : evaluate pending jobs via career-ops batch runner (the agent CLI is
#                      BATCH_CLI in .env, resolved by pipeline/agent_cli.py — which owns the default)
# --skip-pdf         : skip PDF generation (report + tracker only)
# --min-score <N>    : skip tracker for jobs scoring below N (0 = off)
#
# macOS / Linux, and Windows from Git Bash (the bash Git for Windows installs).
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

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

# Parse flags — while/case required to consume value arguments.
#
# Anything not matched here goes to orchestrate.py, which calls parse_args and
# exits on an unrecognized flag. That default is why batch-runner.sh's own
# options were unreachable through run.sh: `./run.sh --batch --parallel 4` sent
# --parallel to the orchestrator and died before scraping. --parallel is the
# flag that decides whether a few-hundred-job queue is finishable at all
# (evaluations run ~2-4 min each, serially by default), and --resume-paused is
# how you recover a batch the CLI rate-limited, so both being unreachable made
# the batch path look worse than it is.
run_batch=false
skip_pdf=false
min_score=""
batch_passthrough=()
orchestrate_args=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --batch)      run_batch=true; shift ;;
    --skip-pdf)   skip_pdf=true; shift ;;
    --min-score)  min_score="$2"; shift 2 ;;
    # batch-runner.sh options, forwarded verbatim. Value-taking:
    --parallel|--limit|--start-from|--max-retries|--rate-limit-sleep)
                  batch_passthrough+=("$1" "$2"); shift 2 ;;
    # Boolean:
    --retry-failed|--resume-paused|--status|--watch)
                  batch_passthrough+=("$1"); shift ;;
    *)            orchestrate_args+=("$1"); shift ;;
  esac
done

# These only reach batch-runner.sh, so without --batch they would do nothing at
# all. Say so rather than running a full scrape and silently ignoring them.
if [[ ${#batch_passthrough[@]} -gt 0 && "$run_batch" != "true" ]]; then
  echo "run.sh: ${batch_passthrough[0]} applies to batch evaluation; pass --batch too." >&2
  exit 2
fi

# Before the first-run profile gate and the scrape, not after them: career-ops'
# runner rejects a CLI it does not know only once the whole run has been spent
# (#187), and a fresh copy would sit through the setup interview first. It needs
# only the flags parsed above — the CLI comes from BATCH_CLI and .env, neither
# of which the profile gate writes. The rule is the registry's
# (pipeline/agent_cli.py); this only asks it, and it says why.
if [[ "$run_batch" == "true" ]]; then
  ( cd "$root" && "$py" -m pipeline.agent_cli --check-batch )
fi

if [ ! -f "$root/career-ops/config/profile.yml" ]; then
  echo "Profile not found — running first-time setup..."
  node "$root/setup-profile.mjs"
fi

"$py" "$root/orchestrate.py" "${orchestrate_args[@]}"

if [[ "$run_batch" == "true" ]]; then
  # The registry resolves BATCH_CLI (reading .env, which the Setup wizard
  # writes) and owns the default — no second copy of it here.
  # From $root: `pipeline` is not pip-installed, so `-m` finds it by cwd.
  # `tr -d '\r'`: Python on Windows ends its lines with CRLF, and `$(...)`
  # strips only the LF, so under Git Bash the value would reach batch-runner.sh
  # as `opencode\r` — a CLI it does not know.
  batch_cli="$(cd "$root" && "$py" -m pipeline.agent_cli --resolved | tr -d '\r')"
  if [[ -z "$batch_cli" ]]; then
    echo "run.sh: could not resolve the agent CLI (python -m pipeline.agent_cli --resolved printed nothing)." >&2
    exit 1
  fi
  batch_args=(--cli "$batch_cli")
  display_str="$batch_cli"
  # The model too: OLLAMA_MODEL (the older, --batch-only name) when set, else
  # AGENT_MODEL / the registry's default for this CLI (`--resolved-model`, which
  # may print nothing — then the CLI starts on its own default and no --model
  # is passed). Without this, gemini's --batch ran on the CLI's own default
  # model, which has ~20 requests/day on a free key where the registry's
  # default has ~500.
  batch_model="${OLLAMA_MODEL:-}"
  if [[ -z "$batch_model" ]]; then
    batch_model="$(cd "$root" && "$py" -m pipeline.agent_cli --resolved-model | tr -d '\r')"
  fi
  if [[ -n "$batch_model" ]]; then
    batch_args+=(--model "$batch_model")
    display_str="$batch_cli / $batch_model"
  fi
  [[ "$skip_pdf" == "true" ]] && batch_args+=(--skip-pdf)
  [[ -n "$min_score" ]] && batch_args+=(--min-score "$min_score")
  # Guarded: "${a[@]}" on an empty array is an unbound-variable error under
  # `set -u` on bash < 4.4, and this script runs wherever the user's bash is.
  [[ ${#batch_passthrough[@]} -gt 0 ]] && batch_args+=("${batch_passthrough[@]}")
  echo ""
  echo "==> Running batch evaluation ($display_str)..."
  bash "$root/career-ops/batch/batch-runner.sh" "${batch_args[@]}"
  # The runner merged its own additions as its last step. A row the agent CLI
  # wrote with an unreadable score was refused there — archived before
  # career-ops#5862, kept in the queue since; this repairs and re-merges either
  # kind, and exits 1 (ending this script, under set -e) unless the merge was
  # clean. See pipeline/merge_additions.py.
  "$py" -m pipeline.merge_additions
fi

